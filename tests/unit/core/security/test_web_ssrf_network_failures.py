"""Regression coverage for SSRF DNS failure branches in web security checks."""

from __future__ import annotations

import ipaddress
import time

import pytest

from elspeth.core.security.web import (
    ALWAYS_BLOCKED_RANGES,
    NetworkError,
    SSRFBlockedError,
    _validate_ip_address,
    validate_url_for_ssrf,
    validate_url_scheme,
)


class TestSSRFDnsFailureBranches:
    """Fail-closed behavior for resolver failures in validate_url_for_ssrf()."""

    def test_dns_timeout_is_translated_to_network_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Resolver timeout must surface as explicit NetworkError."""

        def _slow_resolve(hostname: str) -> list[str]:
            time.sleep(5)  # Much longer than the 0.01s timeout
            return ["127.0.0.1"]

        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", _slow_resolve)

        with pytest.raises(NetworkError, match=r"DNS resolution timeout \(0\.01s\): example\.com"):
            validate_url_for_ssrf("https://example.com/path", timeout=0.01)

    def test_idna_unencodable_hostname_is_wrapped_as_network_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An IDNA-unencodable user hostname (Tier 3 input) surfaces as NetworkError.

        getaddrinfo raises UnicodeError for hostnames that cannot be IDNA-encoded.
        This is recoverable external-boundary input, normalized at the true
        boundary (_resolve_hostname's getaddrinfo catch), not crashed.
        """
        import socket

        def _idna_explode(*args: object, **kwargs: object) -> list[object]:
            raise UnicodeError("label too long")

        monkeypatch.setattr(socket, "getaddrinfo", _idna_explode)

        with pytest.raises(NetworkError, match=r"DNS resolution failed: example\.com: label too long"):
            validate_url_for_ssrf("https://example.com")

    def test_resolver_bug_crashes_rather_than_being_laundered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A bug in our own resolver code propagates raw — never relabeled as NetworkError.

        Offensive-programming doctrine: an unexpected exception escaping
        _resolve_hostname is a bug in code we control. Laundering it into a benign
        NetworkError would hide the defect; Future.result() re-raises the original
        type so the bug surfaces as a crash.
        """

        def _exploding_resolve(hostname: str) -> list[str]:
            raise RuntimeError("resolver bug")

        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", _exploding_resolve)

        with pytest.raises(RuntimeError, match="resolver bug"):
            validate_url_for_ssrf("https://example.com")

    def test_empty_dns_resolution_results_fail_closed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Resolver returning no IPs must fail closed with NetworkError."""
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda hostname: [])

        with pytest.raises(NetworkError, match=r"DNS resolution returned no addresses: example\.com"):
            validate_url_for_ssrf("https://example.com")


class TestURLSchemeErrorRedaction:
    """Scheme-validation diagnostics must not echo attacker-controlled URLs."""

    def test_missing_scheme_error_omits_raw_url_query_fragment_and_secret(self) -> None:
        token = "sk-" + "m" * 20 + "T3Bl" + "bkFJ" + "M" * 20
        raw_url = f"example.com/path?api_key={token}#fragment"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_scheme(raw_url)

        message = str(exc_info.value)
        assert "URL is missing a scheme" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "api_key" not in message
        assert "fragment" not in message

    def test_forbidden_scheme_error_omits_userinfo_query_fragment_and_secret(self) -> None:
        token = "sk-" + "f" * 20 + "T3Bl" + "bkFJ" + "F" * 20
        raw_url = f"ftp://operator:{token}@example.com/download?token={token}#fragment"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_scheme(raw_url)

        message = str(exc_info.value)
        assert "Forbidden URL scheme 'ftp'" in message
        assert "host='example.com'" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "operator:" not in message
        assert "download" not in message
        assert "fragment" not in message

    def test_embedded_credentials_are_rejected_without_echoing_secret(self) -> None:
        token = "sk-" + "c" * 20 + "T3Bl" + "bkFJ" + "C" * 20
        raw_url = f"https://operator:{token}@example.com/private?token={token}"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_scheme(raw_url)

        message = str(exc_info.value)
        assert "URL credentials are not allowed" in message
        assert "host='example.com'" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "operator:" not in message
        assert "private" not in message

    def test_parser_error_omits_raw_netloc_userinfo_and_secret(self) -> None:
        token = "sk-" + "p" * 20 + "T3Bl" + "bkFJ" + "P" * 20
        raw_url = f"http://operator:{token}@\uff0fevil.com/private?token={token}#fragment"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_scheme(raw_url)

        message = str(exc_info.value)
        assert "Malformed URL" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "operator:" not in message
        assert "private" not in message
        assert "fragment" not in message
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_ssrf_validator_parser_error_omits_raw_netloc_userinfo_and_secret(self) -> None:
        token = "sk-" + "v" * 20 + "T3Bl" + "bkFJ" + "V" * 20
        raw_url = f"http://operator:{token}@\uff0fevil.com/private?token={token}#fragment"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_for_ssrf(raw_url)

        message = str(exc_info.value)
        assert "Malformed URL" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "operator:" not in message
        assert "private" not in message
        assert "fragment" not in message
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


# ===========================================================================
# Bug 7.5: DNS timeout effectiveness (daemon thread cleanup)
# ===========================================================================


class TestDnsTimeoutEffectiveness:
    """Bug 7.5: DNS resolution uses a bounded thread pool to avoid resource leaks."""

    @pytest.mark.timing_sensitive
    def test_timeout_does_not_block_caller(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """After timeout, the caller must return promptly without blocking."""

        def _very_slow_resolve(hostname: str) -> list[str]:
            time.sleep(30)
            return ["127.0.0.1"]

        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", _very_slow_resolve)

        start = time.monotonic()
        with pytest.raises(NetworkError, match="DNS resolution timeout"):
            validate_url_for_ssrf("https://example.com", timeout=0.05)
        elapsed = time.monotonic() - start

        # Should return in well under 1 second, not 30
        assert elapsed < 1.0, f"Timeout took {elapsed:.1f}s — caller blocked on DNS thread"

    def test_ssrf_blocked_error_propagated_directly(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """SSRFBlockedError from resolver must propagate unwrapped."""

        def _ssrf_resolve(hostname: str) -> list[str]:
            raise SSRFBlockedError("blocked by test", kind="blocked_range")

        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", _ssrf_resolve)

        with pytest.raises(SSRFBlockedError, match="blocked by test"):
            validate_url_for_ssrf("https://example.com")

    def test_dns_pool_is_bounded(self) -> None:
        """Thread pool must have a fixed upper bound on worker count."""
        from elspeth.core.security.web import _DNS_POOL_SIZE, _dns_pool

        assert _dns_pool._max_workers == _DNS_POOL_SIZE
        assert _DNS_POOL_SIZE <= 16, "Pool size should be modest to prevent resource exhaustion"

    def test_timed_out_dns_tasks_do_not_leave_unbounded_queued_work(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Timed-out resolver tasks must apply backpressure before executor queue growth."""
        import threading

        from elspeth.core.security import web as web_security

        class _NeverCompletingFuture:
            def __init__(self) -> None:
                self.cancel_attempts = 0
                self._callbacks = []

            def result(self, timeout: float | None = None) -> list[str]:
                raise TimeoutError

            def cancel(self) -> bool:
                self.cancel_attempts += 1
                return False

            def add_done_callback(self, callback: object) -> None:
                self._callbacks.append(callback)

        class _RecordingPool:
            def __init__(self) -> None:
                self.futures: list[_NeverCompletingFuture] = []

            def submit(self, fn: object, hostname: str) -> _NeverCompletingFuture:
                future = _NeverCompletingFuture()
                self.futures.append(future)
                return future

        pool = _RecordingPool()
        monkeypatch.setattr(web_security, "_dns_pool", pool)
        monkeypatch.setattr(
            web_security,
            "_dns_capacity",
            threading.BoundedSemaphore(web_security._DNS_POOL_SIZE),
            raising=False,
        )

        for index in range(web_security._DNS_POOL_SIZE):
            with pytest.raises(NetworkError, match="DNS resolution timeout"):
                validate_url_for_ssrf(f"https://example-{index}.com/path", timeout=0.001)

        with pytest.raises(NetworkError, match="DNS resolution capacity exhausted"):
            validate_url_for_ssrf("https://overflow.example.com/path", timeout=0.001)

        assert len(pool.futures) == web_security._DNS_POOL_SIZE
        assert all(future.cancel_attempts == 1 for future in pool.futures)

    def test_dns_capacity_releases_after_successful_future(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Completed resolver futures must release capacity for later requests."""
        import threading
        from concurrent.futures import Future

        from elspeth.core.security import web as web_security

        class _SuccessfulPool:
            def __init__(self) -> None:
                self.submitted = 0

            def submit(self, fn: object, hostname: str) -> Future[list[str]]:
                self.submitted += 1
                future: Future[list[str]] = Future()
                future.set_result(["93.184.216.34"])
                return future

        pool = _SuccessfulPool()
        monkeypatch.setattr(web_security, "_dns_pool", pool)
        monkeypatch.setattr(web_security, "_dns_capacity", threading.BoundedSemaphore(1), raising=False)

        assert web_security._submit_dns_resolution("first.example.com").result() == ["93.184.216.34"]
        assert web_security._submit_dns_resolution("second.example.com").result() == ["93.184.216.34"]
        assert pool.submitted == 2

    def test_dns_capacity_releases_after_exception_future(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Resolver futures that complete with an exception must release capacity."""
        import threading
        from concurrent.futures import Future

        from elspeth.core.security import web as web_security

        class _ExceptionThenSuccessPool:
            def __init__(self) -> None:
                self.submitted = 0

            def submit(self, fn: object, hostname: str) -> Future[list[str]]:
                self.submitted += 1
                future: Future[list[str]] = Future()
                if self.submitted == 1:
                    future.set_exception(NetworkError("resolver failure", kind="dns_failed"))
                else:
                    future.set_result(["93.184.216.34"])
                return future

        pool = _ExceptionThenSuccessPool()
        monkeypatch.setattr(web_security, "_dns_pool", pool)
        monkeypatch.setattr(web_security, "_dns_capacity", threading.BoundedSemaphore(1), raising=False)

        with pytest.raises(NetworkError, match="resolver failure"):
            web_security._submit_dns_resolution("first.example.com").result()

        assert web_security._submit_dns_resolution("second.example.com").result() == ["93.184.216.34"]
        assert pool.submitted == 2

    def test_dns_capacity_releases_when_submit_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A submit failure after capacity acquisition must not leak capacity."""
        import threading
        from concurrent.futures import Future

        from elspeth.core.security import web as web_security

        class _FailOncePool:
            def __init__(self) -> None:
                self.submitted = 0

            def submit(self, fn: object, hostname: str) -> Future[list[str]]:
                self.submitted += 1
                if self.submitted == 1:
                    raise RuntimeError("submit failed")
                future: Future[list[str]] = Future()
                future.set_result(["93.184.216.34"])
                return future

        pool = _FailOncePool()
        monkeypatch.setattr(web_security, "_dns_pool", pool)
        monkeypatch.setattr(web_security, "_dns_capacity", threading.BoundedSemaphore(1), raising=False)

        with pytest.raises(RuntimeError, match="submit failed"):
            web_security._submit_dns_resolution("first.example.com")

        assert web_security._submit_dns_resolution("second.example.com").result() == ["93.184.216.34"]
        assert pool.submitted == 2

    def test_dns_capacity_releases_when_queued_timeout_cancels(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cancelled queued timeout must release capacity through the done callback."""
        import threading
        from concurrent.futures import Future

        from elspeth.core.security import web as web_security

        class _CancellableTimeoutFuture:
            def __init__(self) -> None:
                self.cancel_attempts = 0
                self._callbacks = []

            def result(self, timeout: float | None = None) -> list[str]:
                raise TimeoutError

            def cancel(self) -> bool:
                self.cancel_attempts += 1
                for callback in self._callbacks:
                    callback(self)
                return True

            def add_done_callback(self, callback: object) -> None:
                self._callbacks.append(callback)

        class _TimeoutThenSuccessPool:
            def __init__(self) -> None:
                self.timeout_future = _CancellableTimeoutFuture()
                self.submitted = 0

            def submit(self, fn: object, hostname: str) -> object:
                self.submitted += 1
                if self.submitted == 1:
                    return self.timeout_future
                future: Future[list[str]] = Future()
                future.set_result(["93.184.216.34"])
                return future

        pool = _TimeoutThenSuccessPool()
        monkeypatch.setattr(web_security, "_dns_pool", pool)
        monkeypatch.setattr(web_security, "_dns_capacity", threading.BoundedSemaphore(1), raising=False)

        with pytest.raises(NetworkError, match="DNS resolution timeout"):
            validate_url_for_ssrf("https://first.example.com/path", timeout=0.001)

        result = validate_url_for_ssrf("https://second.example.com/path", timeout=0.001)

        assert result.resolved_ip == "93.184.216.34"
        assert pool.timeout_future.cancel_attempts == 1
        assert pool.submitted == 2


# ===========================================================================
# Bug 7.6: Port parsing
# ===========================================================================


class TestPortParsing:
    """Bug 7.6: Port 0 and invalid ports must be rejected."""

    def test_port_zero_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Port 0 is falsy but must be explicitly blocked."""
        with pytest.raises(SSRFBlockedError, match="Port 0"):
            validate_url_for_ssrf("https://example.com:0/path")

    def test_invalid_port_error_omits_secret_from_exception_chain(self) -> None:
        token = "sk-" + "i" * 20 + "T3Bl" + "bkFJ" + "I" * 20
        raw_url = f"https://example.com:{token}/private?token={token}#fragment"

        with pytest.raises(SSRFBlockedError) as exc_info:
            validate_url_for_ssrf(raw_url)

        message = str(exc_info.value)
        assert "Invalid port in URL" in message
        assert "host='example.com'" in message
        assert "url_sha256=" in message
        assert raw_url not in message
        assert token not in message
        assert "private" not in message
        assert "fragment" not in message
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None

    def test_explicit_port_is_used(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Explicit port (non-zero) should be used in the request."""
        monkeypatch.setattr(
            "elspeth.core.security.web._resolve_hostname",
            lambda hostname: ["93.184.216.34"],
        )
        result = validate_url_for_ssrf("https://example.com:8443/path")
        assert result.port == 8443

    def test_default_https_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No explicit port on HTTPS should default to 443."""
        monkeypatch.setattr(
            "elspeth.core.security.web._resolve_hostname",
            lambda hostname: ["93.184.216.34"],
        )
        result = validate_url_for_ssrf("https://example.com/path")
        assert result.port == 443

    def test_default_http_port(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No explicit port on HTTP should default to 80."""
        monkeypatch.setattr(
            "elspeth.core.security.web._resolve_hostname",
            lambda hostname: ["93.184.216.34"],
        )
        result = validate_url_for_ssrf("http://example.com/path")
        assert result.port == 80


# ===========================================================================
# ALWAYS_BLOCKED_RANGES: unconditional blocking
# ===========================================================================


class TestAlwaysBlockedRanges:
    """ALWAYS_BLOCKED_RANGES cannot be bypassed by allowed_ranges."""

    def test_cloud_metadata_blocked_even_with_allow_private(self) -> None:
        """169.254.169.254 blocked even when allowed_ranges covers everything."""
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("169.254.169.254", allowed_ranges=allow_private)

    @pytest.mark.parametrize(
        "ip",
        [
            "::ffff:168.63.129.16",
            "::a83f:8110",
            "64:ff9b::a83f:8110",
            "2002:a83f:8110::1",
            "::ffff:255.255.255.255",
            "64:ff9b::e000:1",
            "2002:e000:1::1",
            "64:ff9b:1:a9fe:a9:fe00::",
        ],
    )
    def test_embedded_unconditional_destinations_refuse_broad_allowlist(self, ip: str) -> None:
        allowed = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError) as exc_info:
            _validate_ip_address(ip, allowed_ranges=allowed)
        assert exc_info.value.kind == "always_blocked_range"

    @pytest.mark.parametrize("ip", ["::ffff:10.1.2.3", "64:ff9b::a01:203", "2002:a01:203::1"])
    def test_private_embedded_destination_keeps_explicit_allowlist(self, ip: str) -> None:
        _validate_ip_address(ip, allowed_ranges=(ipaddress.ip_network("::/0"),))

    @pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700:4700::1111"])
    def test_public_destination_keeps_default_admission(self, ip: str) -> None:
        _validate_ip_address(ip)

    def test_aws_ipv6_metadata_blocked_even_with_broad_ipv6_allowlist(self) -> None:
        """fd00:ec2::254 blocked even when allowed_ranges covers IPv6."""
        broad_ipv6 = (ipaddress.ip_network("::/0"),)
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("fd00:ec2::254", allowed_ranges=broad_ipv6)

    def test_ipv6_link_local_always_blocked(self) -> None:
        """fe80:: addresses are always blocked (IPv6 link-local)."""
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("fe80::1", allowed_ranges=allow_private)

    def test_ipv4_broadcast_always_blocked(self) -> None:
        """255.255.255.255 is always blocked."""
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("255.255.255.255", allowed_ranges=allow_private)

    def test_ipv4_multicast_always_blocked(self) -> None:
        """224.x.x.x is always blocked."""
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("224.0.0.1", allowed_ranges=allow_private)

    def test_ipv6_multicast_always_blocked(self) -> None:
        """ff02::1 is always blocked."""
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("ff02::1", allowed_ranges=allow_private)

    def test_constant_contains_expected_ranges(self) -> None:
        """Verify ALWAYS_BLOCKED_RANGES has all documented entries."""
        range_strs = {str(r) for r in ALWAYS_BLOCKED_RANGES}
        assert "169.254.0.0/16" in range_strs
        assert "fd00:ec2::254/128" in range_strs
        assert "fe80::/10" in range_strs
        assert "255.255.255.255/32" in range_strs
        assert "224.0.0.0/4" in range_strs
        assert "ff00::/8" in range_strs


# ===========================================================================
# allowed_ranges: selective blocklist bypass
# ===========================================================================


class TestAllowedRanges:
    """allowed_ranges parameter enables selective blocklist bypass."""

    def test_loopback_allowed_when_in_allowed_ranges(self) -> None:
        """127.0.0.1 passes when 127.0.0.0/8 is in allowed_ranges."""
        allowed = (ipaddress.ip_network("127.0.0.0/8"),)
        _validate_ip_address("127.0.0.1", allowed_ranges=allowed)  # Should not raise

    def test_loopback_blocked_without_allowed_ranges(self) -> None:
        """127.0.0.1 is still blocked when allowed_ranges is empty (default)."""
        with pytest.raises(SSRFBlockedError, match="Blocked IP range"):
            _validate_ip_address("127.0.0.1")

    def test_precise_allowlist_only_allows_matching_ip(self) -> None:
        """Allowing 127.0.0.1/32 does NOT allow 127.0.0.2."""
        allowed = (ipaddress.ip_network("127.0.0.1/32"),)
        _validate_ip_address("127.0.0.1", allowed_ranges=allowed)  # OK
        with pytest.raises(SSRFBlockedError):
            _validate_ip_address("127.0.0.2", allowed_ranges=allowed)

    def test_private_range_allowed_selectively(self) -> None:
        """10.0.0.0/8 allowed does not allow 192.168.1.1."""
        allowed = (ipaddress.ip_network("10.0.0.0/8"),)
        _validate_ip_address("10.1.2.3", allowed_ranges=allowed)  # OK
        with pytest.raises(SSRFBlockedError):
            _validate_ip_address("192.168.1.1", allowed_ranges=allowed)

    def test_public_ip_still_allowed_without_allowlist(self) -> None:
        """Public IPs pass even when allowed_ranges is empty."""
        _validate_ip_address("8.8.8.8")  # Should not raise

    def test_cross_family_no_match(self) -> None:
        """IPv4 allowlist does not match IPv6 addresses (cross-family)."""
        allowed = (ipaddress.ip_network("127.0.0.0/8"),)
        # IPv4-mapped IPv6 for 127.0.0.1 — should NOT match IPv4 allowlist
        with pytest.raises(SSRFBlockedError):
            _validate_ip_address("::ffff:127.0.0.1", allowed_ranges=allowed)

    def test_ipv6_allowlist_works(self) -> None:
        """IPv6 allowlist entry matches IPv6 addresses."""
        allowed = (ipaddress.ip_network("::1/128"),)
        _validate_ip_address("::1", allowed_ranges=allowed)  # OK

    def test_ipv6_unspecified_blocked_without_allowed_ranges(self) -> None:
        """``::`` is blocked by default, like its IPv4 twin 0.0.0.0.

        Connecting to the unspecified address reaches listeners on the local
        host, so a hostname resolving to ``::`` must not pass as public.
        """
        with pytest.raises(SSRFBlockedError, match="Blocked IP range"):
            _validate_ip_address("::")

    def test_ipv6_unspecified_not_admitted_by_loopback_allowlist(self) -> None:
        """Allowing ``::1/128`` does not also admit ``::``."""
        allowed = (ipaddress.ip_network("::1/128"),)
        with pytest.raises(SSRFBlockedError, match="Blocked IP range"):
            _validate_ip_address("::", allowed_ranges=allowed)


class TestSpecialPurposeRanges:
    """Special-purpose and IPv4-embedding ranges are not public destinations."""

    @pytest.mark.parametrize(
        "ip",
        [
            "198.18.0.1",  # benchmarking (RFC 2544)
            "192.0.0.192",  # IETF protocol assignments (RFC 6890)
            "240.0.0.1",  # reserved (RFC 1112)
            "::7f00:1",  # IPv4-compatible IPv6 embedding 127.0.0.1 (RFC 4291, deprecated)
            "64:ff9b::7f00:1",  # NAT64 well-known prefix embedding 127.0.0.1 (RFC 6052)
            "2002:7f00:1::1",  # 6to4 embedding 127.0.0.1 (RFC 3056)
        ],
    )
    def test_blocked_by_default(self, ip: str) -> None:
        with pytest.raises(SSRFBlockedError, match="Blocked IP range"):
            _validate_ip_address(ip)

    def test_local_use_nat64_refused_without_translation_configuration(self) -> None:
        with pytest.raises(SSRFBlockedError) as exc_info:
            _validate_ip_address("64:ff9b:1::1")
        assert exc_info.value.kind == "always_blocked_range"

    @pytest.mark.parametrize(
        "ip",
        [
            "168.63.129.16",  # Azure WireServer / platform endpoint
            "::a9fe:a9fe",  # IPv4-compatible form of 169.254.169.254
            "64:ff9b::a9fe:a9fe",  # NAT64 form of 169.254.169.254
            "2002:a9fe:a9fe::1",  # 6to4 form of 169.254.169.254
        ],
    )
    def test_platform_and_embedded_metadata_always_blocked(self, ip: str) -> None:
        """No operator allowlist admits these, matching the IPv4-mapped metadata rule."""
        allow_everything = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address(ip, allowed_ranges=allow_everything)

    @pytest.mark.parametrize("ip", ["8.8.8.8", "2606:4700:4700::1111", "168.63.129.17"])
    def test_public_neighbours_still_allowed(self, ip: str) -> None:
        _validate_ip_address(ip)  # Should not raise


# ===========================================================================
# allowed_ranges through validate_url_for_ssrf
# ===========================================================================


class TestAllowedRangesFullPath:
    """allowed_ranges works end-to-end through validate_url_for_ssrf."""

    def test_loopback_allowed_via_full_validation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """127.0.0.1 passes full validation when allowed."""
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda h: ["127.0.0.1"])
        allowed = (ipaddress.ip_network("127.0.0.0/8"),)
        result = validate_url_for_ssrf("http://localhost/page", allowed_ranges=allowed)
        assert result.resolved_ip == "127.0.0.1"

    def test_hostname_resolving_to_ipv6_unspecified_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A hostname whose only address is ``::`` is refused before any connection."""
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda h: ["::"])
        with pytest.raises(SSRFBlockedError, match="Blocked IP range"):
            validate_url_for_ssrf("http://attacker.example/")

    def test_cloud_metadata_blocked_via_full_validation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """169.254.169.254 blocked via full path even with allow_private."""
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda h: ["169.254.169.254"])
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            validate_url_for_ssrf("http://metadata/", allowed_ranges=allow_private)


class TestSSRFIPv4MappedIPv6MetadataBypass:
    """Regression: elspeth-05f9f00ffa — ::ffff:169.254.169.254 must be blocked
    unconditionally, even when broad IPv6 allowed_ranges bypass ::ffff:0:0/96."""

    def test_ipv4_mapped_metadata_blocked_by_validate_ip(self) -> None:
        """::ffff:169.254.169.254 must be always-blocked, not just standard-blocked."""
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("::ffff:169.254.169.254")

    def test_ipv4_mapped_metadata_blocked_even_with_broad_ipv6_allowlist(self) -> None:
        """Broad IPv6 allowed_ranges must NOT bypass metadata endpoint blocking."""
        broad_ipv6 = (ipaddress.ip_network("::/0"),)
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            _validate_ip_address("::ffff:169.254.169.254", allowed_ranges=broad_ipv6)

    def test_ipv4_mapped_metadata_blocked_via_full_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """End-to-end: DNS returning ::ffff:169.254.169.254 must be blocked."""
        monkeypatch.setattr(
            "elspeth.core.security.web._resolve_hostname",
            lambda h: ["::ffff:169.254.169.254"],
        )
        allow_private = (ipaddress.ip_network("0.0.0.0/0"), ipaddress.ip_network("::/0"))
        with pytest.raises(SSRFBlockedError, match="Always-blocked"):
            validate_url_for_ssrf("http://metadata.internal/", allowed_ranges=allow_private)

    def test_non_metadata_ipv4_mapped_still_allowed(self) -> None:
        """::ffff:10.0.0.1 should still be allowable (not metadata)."""
        allowed = (ipaddress.ip_network("::/0"),)
        _validate_ip_address("::ffff:10.0.0.1", allowed_ranges=allowed)  # must not raise


class TestResolveHostnameOrdering:
    """Regression: _resolve_hostname must preserve DNS resolver ordering."""

    def test_preserves_ip_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """IPs should come back in the order the resolver returned them."""
        import socket

        from elspeth.core.security.web import _resolve_hostname

        # Simulate getaddrinfo returning ordered IPs
        fake_results = [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.3", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.2", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", 0)),  # duplicate
        ]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: fake_results)

        result = _resolve_hostname("example.com")
        assert result == ["10.0.0.3", "10.0.0.1", "10.0.0.2"]


class TestIPv6HostHeaderBrackets:
    """elspeth-7144494104: a literal IPv6 authority must keep its brackets in the
    Host header (parsed.hostname strips them), else non-default ports produce an
    ambiguous/invalid Host like 2606:...:8080."""

    _PUBLIC_IPV6 = "2606:4700:4700::1111"

    def test_literal_ipv6_non_default_port_is_bracketed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda hostname: [self._PUBLIC_IPV6])
        result = validate_url_for_ssrf(f"http://[{self._PUBLIC_IPV6}]:8080/path")
        assert result.host_header == f"[{self._PUBLIC_IPV6}]:8080"

    def test_literal_ipv6_default_port_is_bracketed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda hostname: [self._PUBLIC_IPV6])
        result = validate_url_for_ssrf(f"http://[{self._PUBLIC_IPV6}]/path")
        assert result.host_header == f"[{self._PUBLIC_IPV6}]"

    def test_ipv4_and_dns_host_headers_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("elspeth.core.security.web._resolve_hostname", lambda hostname: ["93.184.216.34"])
        assert validate_url_for_ssrf("http://example.com:8080/p").host_header == "example.com:8080"
        assert validate_url_for_ssrf("http://example.com/p").host_header == "example.com"
