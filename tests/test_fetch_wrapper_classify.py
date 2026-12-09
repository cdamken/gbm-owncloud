"""
Classification tests for python/fetch_wrapper.py get_client().

Verifies the exit code the wrapper returns for each failure shape, which is
the contract the PHP layer (ApiController) maps to a UI state. Regression guard
for the bug where a challenge-step failure was misreported as "bad credentials"
(exit 12), telling the user to re-save a password that was already correct.

No network and no real gbm-mx-api: a stub `gbm_mx_api` package is injected via
PYTHONPATH so GbmClient.login raises a chosen error. Stdlib unittest only, so
CI needs no extra deps.
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER = REPO_ROOT / "python" / "fetch_wrapper.py"

EXIT_MFA_INVALID = 11
EXIT_AUTH_FAILED = 12
EXIT_API_ERROR = 20
EXIT_RATE_LIMITED = 21

# A minimal stand-in for the real gbm-mx-api. GbmClient.login raises the error
# named by the FAKE_RAISE env var so each test exercises one failure shape.
_FAKE_PKG = textwrap.dedent(
    '''
    import os


    class GbmError(Exception):
        pass


    class ApiError(GbmError):
        def __init__(self, message, *, status_code, body=None, request_id=None):
            super().__init__(message)
            self.status_code = status_code
            self.body = body
            self.request_id = request_id

        def __str__(self):
            return f"{super().__str__()} (HTTP {self.status_code})"

        @property
        def detail(self):
            return str(self.args[0]) if self.args else ""


    class AuthError(ApiError):
        def __init__(self, message, *, status_code, body=None, request_id=None, stage=None):
            super().__init__(message, status_code=status_code, body=body, request_id=request_id)
            self.stage = stage


    class RateLimited(ApiError):
        def __init__(self, message="rate limited", *, status_code=429, body=None, request_id=None, retry_after=None):
            super().__init__(message, status_code=status_code, body=body, request_id=request_id)
            self.retry_after = retry_after


    class MfaRequired(GbmError):
        def __init__(self, challenge_type="SOFTWARE_TOKEN_MFA", session="s", user="u"):
            super().__init__("mfa required")
            self.challenge_type = challenge_type
            self.session = session
            self.user = user


    class GbmClient:
        @classmethod
        def login(cls, *, email, password, totp_provider, persist_to=None):
            totp_provider()  # mirror the real call path
            what = os.environ.get("FAKE_RAISE", "")
            if what == "mfa_code_mismatch":
                raise AuthError(
                    "El código que ingresaste es incorrecto.",
                    status_code=422,
                    body={"id": "CodeMismatchException"},
                    stage="mfa",
                )
            if what == "mfa_empty":
                raise AuthError("GBM rechazó la solicitud.", status_code=422, body=None, stage="mfa")
            if what == "mfa_not_authorized":
                raise AuthError(
                    "Invalid session.",
                    status_code=422,
                    body={"id": "NotAuthorizedException"},
                    stage="mfa",
                )
            if what == "mfa_limit":
                raise AuthError(
                    "Attempt limit exceeded.",
                    status_code=422,
                    body={"id": "LimitExceededException"},
                    stage="mfa",
                )
            if what == "mfa_blocked":
                raise AuthError("blocked", status_code=403, body=None, stage="mfa")
            if what == "login_blocked":
                raise AuthError(
                    "POST https://auth.gbm.com/...: authentication failed",
                    status_code=403,
                    body=None,
                    stage="blocked",
                )
            if what == "server_error":
                raise ApiError("POST https://auth.gbm.com/...: 500", status_code=500)
            if what == "credentials":
                raise AuthError(
                    "Usuario o contraseña.",
                    status_code=422,
                    body={"id": "NotAuthorizedException"},
                    stage="credentials",
                )
            if what == "rate_limited":
                raise RateLimited("slow down", status_code=429)
            if what == "api":
                raise ApiError("bad request", status_code=400, body={"id": "InvalidModelState"})
            raise AssertionError("FAKE_RAISE not set")


    def sync(*a, **k):  # pragma: no cover - never reached in these tests
        raise AssertionError("sync should not run when login fails")


    def try_refresh_saved(*a, **k):  # pragma: no cover
        return None
    '''
)


class TestWrapperClassification(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        (tmp / "gbm_mx_api").mkdir()
        (tmp / "gbm_mx_api" / "__init__.py").write_text(_FAKE_PKG)
        self._tmp_path = tmp

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, fake_raise: str) -> int:
        data = self._tmp_path / "data"
        data.mkdir(exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self._tmp_path),
            "LANG": "C.UTF-8",
            "PYTHONPATH": str(self._tmp_path),
            "GBM_EMAIL": "x@example.com",
            "GBM_PASSWORD": "pw",
            "GBM_TOTP": "123456",
            "FAKE_RAISE": fake_raise,
        }
        r = subprocess.run(
            [
                sys.executable,
                str(WRAPPER),
                "--session-path",
                str(data / "session.json"),
                "--data-dir",
                str(data),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return r.returncode

    def test_code_mismatch_is_mfa_invalid(self) -> None:
        self.assertEqual(self._run("mfa_code_mismatch"), EXIT_MFA_INVALID)

    def test_empty_mfa_body_is_mfa_invalid_not_auth_failed(self) -> None:
        self.assertEqual(self._run("mfa_empty"), EXIT_MFA_INVALID)

    def test_not_authorized_in_mfa_is_mfa_invalid_not_auth_failed(self) -> None:
        self.assertEqual(self._run("mfa_not_authorized"), EXIT_MFA_INVALID)

    def test_mfa_limit_is_rate_limited(self) -> None:
        self.assertEqual(self._run("mfa_limit"), EXIT_RATE_LIMITED)

    def test_mfa_blocked_is_mfa_invalid(self) -> None:
        self.assertEqual(self._run("mfa_blocked"), EXIT_MFA_INVALID)

    def test_login_blocked_is_api_error_not_mfa(self) -> None:
        # A 401/403 block at the login step must NOT reopen the code modal.
        self.assertEqual(self._run("login_blocked"), EXIT_API_ERROR)

    def test_server_error_is_api_error_not_crash(self) -> None:
        # A 5xx must not be reported as a wrong code (would burn another TOTP).
        self.assertEqual(self._run("server_error"), EXIT_API_ERROR)

    def test_credentials_stage_is_auth_failed(self) -> None:
        self.assertEqual(self._run("credentials"), EXIT_AUTH_FAILED)

    def test_rate_limited_is_rate_limited(self) -> None:
        self.assertEqual(self._run("rate_limited"), EXIT_RATE_LIMITED)

    def test_other_api_error_is_api_error_not_crash(self) -> None:
        self.assertEqual(self._run("api"), EXIT_API_ERROR)


if __name__ == "__main__":
    unittest.main()
