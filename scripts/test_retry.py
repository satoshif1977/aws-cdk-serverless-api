"""
retry.py のユニットテスト

sleep / rand を注入することで、実待機ゼロかつ決定的に検証する。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from retry import (
    DEFAULT_CONFIG,
    RETRYABLE_ERROR_CODES,
    RETRYABLE_STATUS_CODES,
    RetryConfig,
    compute_delay,
    extract_error_code,
    extract_status_code,
    is_retryable,
    retry_call,
    with_retry,
)


# ── ヘルパー ──────────────────────────────────────────────────
def make_client_error(code: str = "ThrottlingException", status: int = 429) -> ClientError:
    """指定のエラーコード／ステータスを持つ ClientError を組み立てる"""
    return ClientError(
        {
            "Error": {"Code": code, "Message": code + " が発生しました"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "TestOperation",
    )


class RecordingSleep:
    """待機を実行せずに呼ばれた秒数だけ記録する sleep の代役"""

    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


# ── RetryConfig ───────────────────────────────────────────────
class TestRetryConfig:
    def test_既定値(self) -> None:
        assert DEFAULT_CONFIG.max_attempts == 3
        assert DEFAULT_CONFIG.base_delay == 0.5
        assert DEFAULT_CONFIG.max_delay == 8.0
        assert DEFAULT_CONFIG.jitter is True

    def test_max_attempts_が0以下なら例外(self) -> None:
        with pytest.raises(ValueError, match="max_attempts"):
            RetryConfig(max_attempts=0)

    def test_base_delay_が0以下なら例外(self) -> None:
        with pytest.raises(ValueError, match="base_delay"):
            RetryConfig(base_delay=0)

    def test_max_delay_が_base_delay_未満なら例外(self) -> None:
        with pytest.raises(ValueError, match="max_delay"):
            RetryConfig(base_delay=5.0, max_delay=1.0)

    def test_不変(self) -> None:
        with pytest.raises(Exception):
            DEFAULT_CONFIG.max_attempts = 99  # type: ignore[misc]


# ── エラー情報の取り出し ──────────────────────────────────────
class TestExtractErrorCode:
    def test_ClientErrorからコードを取得(self) -> None:
        assert extract_error_code(make_client_error("SlowDown")) == "SlowDown"

    def test_ClientError以外は空文字(self) -> None:
        assert extract_error_code(ValueError("なにか")) == ""

    def test_Errorキーが無ければ空文字(self) -> None:
        exc = ClientError({"ResponseMetadata": {}}, "Op")
        assert extract_error_code(exc) == ""

    def test_responseが辞書でなければ空文字(self) -> None:
        """botocore 以外の経路で response が壊れていても落ちないこと"""
        exc = make_client_error()
        exc.response = "こわれた"  # type: ignore[assignment]
        assert extract_error_code(exc) == ""


class TestExtractStatusCode:
    def test_ステータスコードを取得(self) -> None:
        assert extract_status_code(make_client_error(status=503)) == 503

    def test_ClientError以外はNone(self) -> None:
        assert extract_status_code(ValueError("なにか")) is None

    def test_メタデータが無ければNone(self) -> None:
        exc = ClientError({"Error": {"Code": "X"}}, "Op")
        assert extract_status_code(exc) is None

    def test_responseが辞書でなければNone(self) -> None:
        exc = make_client_error()
        exc.response = None  # type: ignore[assignment]
        assert extract_status_code(exc) is None


# ── リトライ可否の判定 ────────────────────────────────────────
class TestIsRetryable:
    @pytest.mark.parametrize(
        "code",
        [
            "ThrottlingException",
            "TooManyRequestsException",
            "ProvisionedThroughputExceededException",
            "ServiceException",
            "InternalServerError",
            "ServiceUnavailableException",
            "RequestTimeout",
            "SlowDown",
        ],
    )
    def test_リトライ対象のエラーコード(self, code: str) -> None:
        assert code in RETRYABLE_ERROR_CODES
        assert is_retryable(make_client_error(code, status=400)) is True

    @pytest.mark.parametrize(
        "code",
        [
            "ResourceNotFoundException",
            "AccessDeniedException",
            "ValidationException",
            "UnrecognizedClientException",
        ],
    )
    def test_リトライ不能なエラーコード(self, code: str) -> None:
        assert is_retryable(make_client_error(code, status=400)) is False

    @pytest.mark.parametrize("status", sorted(RETRYABLE_STATUS_CODES))
    def test_ステータスコードだけでも判定できる(self, status: int) -> None:
        assert is_retryable(make_client_error("UnknownCode", status)) is True

    @pytest.mark.parametrize("status", [400, 403, 404, 409])
    def test_4xxはリトライしない(self, status: int) -> None:
        assert is_retryable(make_client_error("UnknownCode", status)) is False

    @pytest.mark.parametrize(
        "exc",
        [
            ConnectTimeoutError(endpoint_url="https://example.com"),
            ReadTimeoutError(endpoint_url="https://example.com"),
            EndpointConnectionError(endpoint_url="https://example.com"),
        ],
    )
    def test_ネットワーク層の一時障害はリトライ対象(self, exc: BaseException) -> None:
        assert is_retryable(exc) is True

    def test_無関係な例外はリトライしない(self) -> None:
        assert is_retryable(ValueError("なにか")) is False
        assert is_retryable(KeyError("なにか")) is False


# ── 待機時間の計算 ────────────────────────────────────────────
class TestComputeDelay:
    def test_指数バックオフ(self) -> None:
        cfg = RetryConfig(base_delay=1.0, max_delay=100.0, jitter=False)
        assert compute_delay(1, cfg) == 1.0
        assert compute_delay(2, cfg) == 2.0
        assert compute_delay(3, cfg) == 4.0
        assert compute_delay(4, cfg) == 8.0

    def test_max_delayで頭打ちになる(self) -> None:
        cfg = RetryConfig(base_delay=1.0, max_delay=3.0, jitter=False)
        assert compute_delay(10, cfg) == 3.0

    def test_フルジッターは0から上限の間に散る(self) -> None:
        cfg = RetryConfig(base_delay=2.0, max_delay=100.0, jitter=True)
        assert compute_delay(1, cfg, rand=lambda: 0.0) == 0.0
        assert compute_delay(1, cfg, rand=lambda: 1.0) == 2.0
        assert compute_delay(1, cfg, rand=lambda: 0.5) == 1.0

    def test_試行回数が大きくてもオーバーフローしない(self) -> None:
        cfg = RetryConfig(base_delay=1.0, max_delay=5.0, jitter=False)
        assert compute_delay(10000, cfg) == 5.0

    def test_attemptが0以下なら例外(self) -> None:
        with pytest.raises(ValueError, match="attempt"):
            compute_delay(0)


# ── retry_call ────────────────────────────────────────────────
class TestRetryCall:
    def test_成功時はそのまま返る(self) -> None:
        func = MagicMock(return_value={"ok": True})
        assert retry_call(func) == {"ok": True}
        assert func.call_count == 1

    def test_引数がそのまま渡る(self) -> None:
        func = MagicMock(return_value="x")
        retry_call(func, "pos", key="val")
        func.assert_called_once_with("pos", key="val")

    def test_スロットリング後に成功する(self) -> None:
        func = MagicMock(side_effect=[make_client_error(), {"ok": True}])
        sleep = RecordingSleep()
        assert retry_call(func, sleep=sleep, rand=lambda: 1.0) == {"ok": True}
        assert func.call_count == 2
        assert sleep.calls == [0.5]

    def test_試行回数を使い切ると元の例外が送出される(self) -> None:
        exc = make_client_error()
        func = MagicMock(side_effect=exc)
        sleep = RecordingSleep()
        with pytest.raises(ClientError) as got:
            retry_call(func, sleep=sleep, rand=lambda: 1.0)
        assert got.value is exc
        assert func.call_count == DEFAULT_CONFIG.max_attempts
        assert sleep.calls == [0.5, 1.0]

    def test_リトライ不能な例外は即座に送出される(self) -> None:
        func = MagicMock(side_effect=make_client_error("ResourceNotFoundException", 400))
        sleep = RecordingSleep()
        with pytest.raises(ClientError):
            retry_call(func, sleep=sleep)
        assert func.call_count == 1
        assert sleep.calls == []

    def test_独自例外でラップしない(self) -> None:
        exc = make_client_error("ResourceNotFoundException", 400)
        func = MagicMock(side_effect=exc)
        with pytest.raises(ClientError) as got:
            retry_call(func)
        assert got.value is exc

    def test_max_attempts_1ならリトライしない(self) -> None:
        func = MagicMock(side_effect=make_client_error())
        sleep = RecordingSleep()
        with pytest.raises(ClientError):
            retry_call(func, config=RetryConfig(max_attempts=1), sleep=sleep)
        assert func.call_count == 1
        assert sleep.calls == []

    def test_on_retryが呼ばれる(self) -> None:
        func = MagicMock(side_effect=[make_client_error(), "ok"])
        seen: list[tuple[int, float]] = []

        def on_retry(attempt: int, delay: float, exc: BaseException) -> None:
            seen.append((attempt, delay))

        retry_call(func, sleep=RecordingSleep(), rand=lambda: 1.0, on_retry=on_retry)
        assert seen == [(1, 0.5)]

    def test_ネットワーク例外でもリトライする(self) -> None:
        func = MagicMock(
            side_effect=[ConnectTimeoutError(endpoint_url="https://example.com"), "ok"]
        )
        assert retry_call(func, sleep=RecordingSleep()) == "ok"
        assert func.call_count == 2


# ── with_retry ────────────────────────────────────────────────
class TestWithRetry:
    def test_デコレータとして動く(self) -> None:
        calls = {"n": 0}

        @with_retry(sleep=RecordingSleep(), rand=lambda: 1.0)
        def flaky() -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise make_client_error()
            return "ok"

        assert flaky() == "ok"
        assert calls["n"] == 2

    def test_メタデータが保持される(self) -> None:
        @with_retry()
        def sample() -> None:
            """サンプルの docstring"""

        assert sample.__name__ == "sample"
        assert sample.__doc__ == "サンプルの docstring"
