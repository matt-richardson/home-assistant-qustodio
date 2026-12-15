"""Qustodio API client."""

from __future__ import annotations

import asyncio
import logging
import random
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
from homeassistant.util import dt as dt_util

from .const import LOGIN_RESULT_OK, RULES_WEEKDAY_CODES, URL_ROUTINES, URL_RULES
from .exceptions import (
    QustodioAPIError,
    QustodioAuthenticationError,
    QustodioConnectionError,
    QustodioDataError,
    QustodioRateLimitError,
)
from .models import CoordinatorData, DeviceData, ProfileContext, ProfileData, RetryConfig
from .qustodioapi_routines import QustodioRoutinesMixin
from .screen_time import ScreenTimeSplit, daily_quota, has_routine_time, routine_counting_map, split_screen_time

_LOGGER = logging.getLogger(__name__)
TIMEOUT = 15
RETRY_MAX_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0
RETRY_MAX_DELAY = 30.0
RETRY_EXPONENTIAL_BASE = 2

# Qustodio API URLs - these are based on reverse engineering and may change
URL_LOGIN = "https://api.qustodio.com/v1/oauth2/access_token"
URL_ACCOUNT = "https://api.qustodio.com/v1/accounts/me"
URL_PROFILES = "https://api.qustodio.com/v1/accounts/{}/profiles/"
URL_DEVICES = "https://api.qustodio.com/v1/accounts/{}/devices"
URL_HOURLY_SUMMARY = "https://api.qustodio.com/v2/accounts/{}/profiles/{}/summary_hourly?date={}"
URL_ACTIVITY = "https://api.qustodio.com/v1/accounts/{}/profiles/{}/activity"

# Client credentials - these are extracted from the mobile app and may change
CLIENT_ID = "264ca1d226906aa08b03"
CLIENT_SECRET = "3e8826cbed3b996f8b206c7d6a4b2321529bc6bd"


class QustodioApi(QustodioRoutinesMixin):  # pylint: disable=too-many-instance-attributes
    """Qustodio API client.

    Note: 9 instance attributes are necessary for API client state management:
    - Authentication: username, password, access_token, refresh_token, expires_in
    - Account context: account_id, account_uid
    - Configuration: retry_config
    - Session: session (for connection pooling)
    """

    def __init__(
        self,
        username: str,
        password: str,
        retry_config: RetryConfig | None = None,
    ) -> None:
        """Initialize the API client.

        Args:
            username: Qustodio account username
            password: Qustodio account password
            retry_config: Optional retry configuration
        """
        self._username = username
        self._password = password
        self._retry_config = retry_config or RetryConfig()
        self._session: aiohttp.ClientSession | None = None
        # Last good routine uid -> counts-toward-limit map per profile uid, reused when a fetch fails
        self._routine_counts_cache: dict[str, dict[str, bool]] = {}
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_in: datetime | None = None
        self._account_id: str | None = None
        self._account_uid: str | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._retry_config.timeout),
                headers={"User-Agent": "Qustodio/2.0.0 (Android)"},
            )
        return self._session

    async def close(self) -> None:
        """Close the aiohttp session."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _should_retry(self, exception: Exception, attempt: int) -> bool:
        """Determine if request should be retried.

        Args:
            exception: The exception that occurred
            attempt: Current attempt number (1-indexed)

        Returns:
            True if request should be retried
        """
        if attempt >= self._retry_config.max_attempts:
            return False

        # Don't retry auth errors - they won't succeed without new credentials
        if isinstance(exception, QustodioAuthenticationError):
            return False

        # Retry on connection errors, timeouts, and rate limits
        if isinstance(exception, (QustodioConnectionError, QustodioRateLimitError, asyncio.TimeoutError)):
            return True

        # Retry on server errors (5xx)
        if isinstance(exception, QustodioAPIError) and exception.status_code is not None:
            return 500 <= exception.status_code < 600

        return False

    async def _retry_delay(self, attempt: int) -> None:
        """Calculate and sleep for retry delay with exponential backoff and jitter.

        Args:
            attempt: Current attempt number (1-indexed)
        """
        # Exponential backoff: base_delay * (2 ^ (attempt - 1))
        delay = self._retry_config.base_delay * (self._retry_config.exponential_base ** (attempt - 1))
        delay = min(delay, self._retry_config.max_delay)
        jitter = delay * 0.25 * (2 * random.random() - 1)
        delay = delay + jitter
        _LOGGER.debug("Retry attempt %d: waiting %.2f seconds", attempt, delay)
        await asyncio.sleep(delay)

    def _log_api_response(self, endpoint: str, status: int, data: Any = None, error: str | None = None) -> None:
        """Log API response for debugging (with sensitive data redacted).

        Args:
            endpoint: API endpoint name (e.g., "login", "profiles", "devices")
            status: HTTP status code
            data: Response data (will be redacted if sensitive)
            error: Error message if request failed
        """
        if _LOGGER.isEnabledFor(logging.DEBUG):
            log_data = {"endpoint": endpoint, "status": status}

            if error:
                log_data["error"] = error
            elif data is not None:
                # Redact sensitive fields and log full data
                redacted = self._redact_sensitive_data(data)
                log_data["data"] = redacted

            _LOGGER.debug("API Response: %s", log_data)

    def _redact_sensitive_data(self, data: Any) -> Any:
        """Redact sensitive data from logging.

        Args:
            data: Data structure to redact

        Returns:
            Copy of data with sensitive fields redacted
        """
        if isinstance(data, dict):
            redacted = {}
            sensitive_keys = {
                "access_token",
                "password",
                "token",
                "email",
                "latitude",
                "longitude",
                "id",
                "uid",
                "device_id",
                "lastseen",
            }
            for key, value in data.items():
                if key in sensitive_keys:
                    redacted[key] = "**REDACTED**"
                elif isinstance(value, (dict, list)):
                    redacted[key] = self._redact_sensitive_data(value)
                else:
                    redacted[key] = value
            return redacted
        if isinstance(data, list):
            return [self._redact_sensitive_data(item) for item in data]
        return data

    async def _do_refresh_request(self, session: aiohttp.ClientSession) -> str:
        """Perform token refresh using refresh token.

        Args:
            session: The aiohttp session

        Returns:
            LOGIN_RESULT_OK on success

        Raises:
            QustodioAuthenticationError: Refresh token invalid or expired
            QustodioRateLimitError: Rate limit exceeded
            QustodioAPIError: API returned error
            QustodioDataError: Response missing data
        """
        if not self._refresh_token:
            raise QustodioAuthenticationError("No refresh token available")

        data = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
        }

        async with session.post(URL_LOGIN, data=data) as response:
            if response.status == 401:
                _LOGGER.warning("Refresh token expired or invalid, will try password auth")
                # Clear the refresh token as it's no longer valid
                self._refresh_token = None
                raise QustodioAuthenticationError("Refresh token expired or invalid")

            if response.status == 429:
                _LOGGER.error("Rate limit exceeded during token refresh")
                raise QustodioRateLimitError("API rate limit exceeded")

            if response.status != 200:
                text = await response.text()
                _LOGGER.error("Token refresh failed with status %s: %s", response.status, text)
                raise QustodioAPIError(
                    f"Token refresh failed with status {response.status}",
                    status_code=response.status,
                )

            response_data = await response.json()
            self._log_api_response("refresh_token", response.status, response_data)

            if "access_token" not in response_data:
                _LOGGER.error("No access token in refresh response")
                raise QustodioDataError("Response missing access token")

            self._access_token = response_data["access_token"]
            self._expires_in = datetime.now() + timedelta(seconds=response_data.get("expires_in", 3600))
            # Update refresh token if a new one is provided
            if "refresh_token" in response_data:
                self._refresh_token = response_data["refresh_token"]
            _LOGGER.debug("Token refresh successful")
            return LOGIN_RESULT_OK

    async def _do_login_request(self, session: aiohttp.ClientSession, data: dict[str, str]) -> str:
        """Perform the login API request.

        Args:
            session: The aiohttp session
            data: Login credentials data

        Returns:
            LOGIN_RESULT_OK on success

        Raises:
            QustodioAuthenticationError: Invalid credentials
            QustodioRateLimitError: Rate limit exceeded
            QustodioAPIError: API returned error
            QustodioDataError: Response missing data
        """
        async with session.post(URL_LOGIN, data=data) as response:
            if response.status == 401:
                _LOGGER.error("Unauthorized: Invalid credentials")
                raise QustodioAuthenticationError("Invalid username or password")

            if response.status == 429:
                _LOGGER.error("Rate limit exceeded")
                raise QustodioRateLimitError("API rate limit exceeded")

            if response.status != 200:
                text = await response.text()
                _LOGGER.error("Login failed with status %s: %s", response.status, text)
                raise QustodioAPIError(
                    f"Login failed with status {response.status}",
                    status_code=response.status,
                )

            response_data = await response.json()
            self._log_api_response("login", response.status, response_data)

            if "access_token" not in response_data:
                _LOGGER.error("No access token in response")
                raise QustodioDataError("Response missing access token")

            self._access_token = response_data["access_token"]
            self._expires_in = datetime.now() + timedelta(seconds=response_data.get("expires_in", 3600))
            # Store refresh token if provided
            if "refresh_token" in response_data:
                self._refresh_token = response_data["refresh_token"]
                _LOGGER.debug("Refresh token stored for future use")
            _LOGGER.debug("Login successful")
            return LOGIN_RESULT_OK

    async def login(self) -> str:  # pylint: disable=too-many-branches
        """Login to Qustodio API with retry logic.

        Attempts to use refresh token if available, falls back to password authentication.

        Returns LOGIN_RESULT_OK for backward compatibility.

        Raises:
            QustodioAuthenticationError: Invalid credentials
            QustodioConnectionError: Network/connection issues
            QustodioAPIError: API returned unexpected error
            QustodioDataError: Response missing expected data
        """
        # If we have a valid access token, no need to login
        if self._access_token is not None and self._expires_in is not None and self._expires_in > datetime.now():
            return LOGIN_RESULT_OK

        # Try token refresh first if we have a refresh token
        if self._refresh_token:
            _LOGGER.debug("Attempting token refresh")
            try:
                session = await self._get_session()
                return await self._do_refresh_request(session)
            except QustodioAuthenticationError:
                # Refresh token is invalid/expired, fall through to password auth
                _LOGGER.info("Refresh token failed, falling back to password authentication")
            except (QustodioConnectionError, QustodioRateLimitError, QustodioAPIError) as err:
                # For other errors, retry the refresh
                _LOGGER.warning("Token refresh error: %s, will retry with password auth", err)

        # Fall back to password authentication
        _LOGGER.debug("Logging in to Qustodio API with password")

        data = {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "password",
            "username": self._username,
            "password": self._password,
        }

        last_exception: Exception | None = None
        for attempt in range(1, self._retry_config.max_attempts + 1):
            try:
                session = await self._get_session()
                return await self._do_login_request(session, data)

            except asyncio.TimeoutError as err:
                _LOGGER.debug("Login timeout (attempt %d/%d)", attempt, self._retry_config.max_attempts)
                last_exception = QustodioConnectionError("Connection timeout during login")
                if not self._should_retry(last_exception, attempt):
                    raise last_exception from err
                await self._retry_delay(attempt)
            except aiohttp.ClientError as err:
                _LOGGER.debug(
                    "Login connection error (attempt %d/%d): %s", attempt, self._retry_config.max_attempts, err
                )
                last_exception = QustodioConnectionError(f"Connection error during login: {err}")
                if not self._should_retry(last_exception, attempt):
                    raise last_exception from err
                await self._retry_delay(attempt)
            except (
                QustodioAuthenticationError,
                QustodioRateLimitError,
                QustodioAPIError,
                QustodioDataError,
            ) as err:
                last_exception = err
                if not self._should_retry(err, attempt):
                    raise
                _LOGGER.warning(
                    "Retryable error during login (attempt %d/%d)", attempt, self._retry_config.max_attempts
                )
                await self._retry_delay(attempt)
            except Exception as err:
                _LOGGER.error("Unexpected login error: %s", err)
                raise QustodioAPIError(f"Unexpected error during login: {err}") from err

        # If we exhausted retries, raise the last exception
        if last_exception:
            raise last_exception
        raise QustodioAPIError("Login failed after all retry attempts")

    async def _fetch_account_info(self, session: aiohttp.ClientSession, headers: dict[str, str]) -> None:
        """Fetch and store account information."""
        async with session.get(URL_ACCOUNT, headers=headers) as response:
            if response.status == 401:
                raise QustodioAuthenticationError("Token expired or invalid")
            if response.status == 429:
                raise QustodioRateLimitError("API rate limit exceeded")
            if response.status != 200:
                raise QustodioAPIError(
                    f"Failed to get account info: HTTP {response.status}",
                    status_code=response.status,
                )

            account_data = await response.json()
            self._log_api_response("account", response.status, account_data)
            if "id" not in account_data:
                raise QustodioDataError("Account data missing required 'id' field")
            self._account_id = account_data["id"]
            self._account_uid = account_data.get("uid", account_data["id"])

    async def _fetch_devices(self, session: aiohttp.ClientSession, headers: dict[str, str]) -> dict[str, Any]:
        """Fetch devices from API."""
        _LOGGER.debug("Getting devices")
        devices = {}
        try:
            async with session.get(URL_DEVICES.format(self._account_id), headers=headers) as response:
                if response.status == 200:
                    devices_data = await response.json()
                    self._log_api_response("devices", response.status, devices_data)
                    devices = {device["id"]: device for device in devices_data}
                else:
                    self._log_api_response("devices", response.status, error=f"HTTP {response.status}")
                    _LOGGER.warning("Failed to get devices: %s", response.status)
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.warning("Error getting devices: %s", err)
        return devices

    async def _fetch_profiles(self, session: aiohttp.ClientSession, headers: dict[str, str]) -> list[dict[str, Any]]:
        """Fetch profiles from API."""
        _LOGGER.debug("Getting profiles")
        async with session.get(URL_PROFILES.format(self._account_id), headers=headers) as response:
            if response.status == 401:
                raise QustodioAuthenticationError("Token expired or invalid")
            if response.status == 429:
                raise QustodioRateLimitError("API rate limit exceeded")
            if response.status != 200:
                raise QustodioAPIError(
                    f"Failed to get profiles: HTTP {response.status}",
                    status_code=response.status,
                )

            profiles_data = await response.json()
            self._log_api_response("profiles", response.status, profiles_data)
            if not isinstance(profiles_data, list):
                raise QustodioDataError("Profiles data is not a list")
            return profiles_data

    def _check_device_tampering(
        self,
        profile_data: dict[str, Any],
        profile: dict[str, Any],
        devices: dict[str, Any],
    ) -> None:
        """Check for unauthorized device removal."""
        device_ids = profile.get("device_ids", [])
        for device_id in device_ids:
            if device_id in devices:
                device = devices[device_id]
                alerts = device.get("alerts", {})
                if alerts.get("unauthorized_remove", False):
                    profile_data["unauthorized_remove"] = True
                    profile_data["device_tampered"] = device.get("name", "Unknown")

    def _set_location_data(
        self,
        profile_data: dict[str, Any],
        profile: dict[str, Any],
        devices: dict[str, Any],
    ) -> None:
        """Set current device and location data."""
        status = profile.get("status", {})
        location = status.get("location", {})
        device_id = location.get("device")

        if profile_data["is_online"] and device_id and device_id in devices:
            profile_data["current_device"] = devices[device_id].get("name")
        else:
            profile_data["current_device"] = None

        profile_data["latitude"] = location.get("latitude")
        profile_data["longitude"] = location.get("longitude")
        profile_data["accuracy"] = location.get("accuracy", 0)
        profile_data["lastseen"] = status.get("lastseen")
        profile_data["questionable_events_count"] = status.get("questionable_events", {}).get("count", 0)

    async def _fetch_rules_data(
        self,
        session: aiohttp.ClientSession,
        headers: dict[str, str],
        profile_data: dict[str, Any],
        dow: str,
    ) -> None:
        """Fetch quota and rule-based lock/pause/tracking state for a profile.

        Also stashes the weekday->hour-bitmask restricted-hours map on
        ``profile_data["time_ranges"]``, reusing this same rules request
        instead of issuing a second one for it.
        """
        profile_id = profile_data["id"]
        profile_name = profile_data["name"]
        profile_data["quota"] = None  # unknown until the rules are read; None also means no limit
        profile_data["is_lock_computer"] = False
        profile_data["is_lock_navigation"] = False
        profile_data["pause_internet_ends_at"] = None
        profile_data["location_tracking_enabled"] = False
        profile_data["panic_button_enabled"] = False
        try:
            async with session.get(
                URL_RULES.format(self._account_id, profile_id),
                headers=headers,
            ) as response:
                if response.status == 200:
                    rules_data = await response.json()
                    self._log_api_response(f"rules/{profile_name}", response.status, rules_data)
                    time_restrictions = rules_data.get("time_restrictions", {})
                    profile_data["time_ranges"] = time_restrictions.get("time_ranges", {})
                    profile_data["quota"] = daily_quota(time_restrictions, dow)
                    profile_data["is_lock_computer"] = time_restrictions.get("is_lock_computer", False)
                    profile_data["is_lock_navigation"] = time_restrictions.get("is_lock_navigation", False)
                    profile_data["pause_internet_ends_at"] = time_restrictions.get("pause_internet", {}).get("ends_at")
                    profile_data["location_tracking_enabled"] = rules_data.get("location", {}).get("enabled", False)
                    profile_data["panic_button_enabled"] = bool(rules_data.get("panic", {}).get("mode", 0))
                else:
                    self._log_api_response(f"rules/{profile_name}", response.status, error=f"HTTP {response.status}")
                    _LOGGER.debug("No rules found for profile %s", profile_name)
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.warning("Failed to get rules for profile %s: %s", profile_name, err)

    async def _fetch_screen_time(
        self,
        session: aiohttp.ClientSession,
        headers: dict[str, str],
        profile_data: dict[str, Any],
    ) -> ScreenTimeSplit:
        """Fetch today's screen time for a profile, split into total and counted minutes.

        Routines are only requested when the hourly data contains routine time.

        Returns:
            The total and counted minutes; zeros if the hourly data is unavailable.
        """
        profile_uid = profile_data["uid"]
        profile_name = profile_data["name"]
        hourly_data: list[dict[str, Any]] | None = None
        try:
            async with session.get(
                URL_HOURLY_SUMMARY.format(self._account_uid, profile_uid, dt_util.now().date()),
                headers=headers,
            ) as response:
                if response.status == 200:
                    hourly_data = await response.json()
                    self._log_api_response(f"screen_time/{profile_name}", response.status, hourly_data)
                else:
                    self._log_api_response(
                        f"screen_time/{profile_name}", response.status, error=f"HTTP {response.status}"
                    )
                    _LOGGER.debug("Hourly summary not available for profile %s", profile_name)
        except (asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.warning("Failed to get screen time for profile %s: %s", profile_name, err)
        if hourly_data is None:
            return ScreenTimeSplit(0, 0)
        counts: dict[str, bool] = {}
        if has_routine_time(hourly_data):
            counts = await self._fetch_routine_counts(session, headers, profile_data) or {}
        return split_screen_time(hourly_data, counts)

    async def _fetch_routine_counts(
        self,
        session: aiohttp.ClientSession,
        headers: dict[str, str],
        profile_data: dict[str, Any],
    ) -> dict[str, bool] | None:
        """Fetch whether each of a profile's routines counts toward the daily limit.

        Successful results are cached per profile and reused when a later fetch
        fails, so counted time doesn't jump to the total for a single bad poll.

        Returns:
            Routine uid -> counts flag; the last good result if this fetch fails;
            or None if there has never been a good result (callers then count all
            routine time, as before).
        """
        profile_uid = profile_data["uid"]
        profile_name = profile_data["name"]
        try:
            async with session.get(
                URL_ROUTINES.format(self._account_uid, profile_uid),
                headers=headers,
            ) as response:
                if response.status == 200:
                    routines = await response.json()
                    self._log_api_response(f"routines/{profile_name}", response.status, routines)
                    if isinstance(routines, dict):
                        counts = routine_counting_map(routines.get("items_list", []))
                        self._routine_counts_cache[profile_uid] = counts
                        return counts
                    _LOGGER.debug("Unexpected routines response for profile %s: %s", profile_name, routines)
                else:
                    self._log_api_response(f"routines/{profile_name}", response.status, error=f"HTTP {response.status}")
        except (asyncio.TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.debug("Failed to get routines for profile %s: %s", profile_name, err)
        return self._routine_counts_cache.get(profile_uid)

    async def _process_profile(self, ctx: ProfileContext) -> dict[str, Any]:
        """Process a single profile and gather all its data."""
        _LOGGER.debug("Processing profile: %s", ctx.profile["name"])
        profile_data = {
            "id": ctx.profile["id"],
            "uid": ctx.profile.get("uid", ctx.profile["id"]),
            "name": ctx.profile["name"],
            "is_online": ctx.profile.get("status", {}).get("is_online", False),
            "unauthorized_remove": False,
            "device_tampered": None,
            "device_count": ctx.profile.get("device_count", 0),
            "device_ids": ctx.profile.get("device_ids", []),
        }

        self._check_device_tampering(profile_data, ctx.profile, ctx.devices)
        self._set_location_data(profile_data, ctx.profile, ctx.devices)

        await self._fetch_rules_data(ctx.session, ctx.headers, profile_data, ctx.dow)
        split = await self._fetch_screen_time(ctx.session, ctx.headers, profile_data)
        profile_data["time"] = split.counted_minutes
        profile_data["total_screen_time"] = split.total_minutes

        return profile_data

    async def get_data(self) -> CoordinatorData:
        """Get data from Qustodio API with retry logic.

        Login runs once (with its own retry); the data fetch is retried separately
        so a transient blip mid-fetch recovers within the poll.

        Raises:
            QustodioAuthenticationError: Authentication failed
            QustodioConnectionError: Network/connection issues
            QustodioAPIError: API returned unexpected error
            QustodioDataError: Response missing expected data
        """
        _LOGGER.debug("Getting data from Qustodio API")
        await self.login()
        return await self._fetch_with_retry()

    async def _fetch_with_retry(self) -> CoordinatorData:
        """Run the data fetch, retrying transient connection errors with backoff.

        Returns:
            The fetched coordinator data.

        Raises:
            QustodioConnectionError: Connection failed after all retry attempts.
            QustodioAuthenticationError / QustodioAPIError / QustodioDataError:
                Propagated unchanged (not retried here).
        """
        last_exception: QustodioConnectionError | None = None
        for attempt in range(1, self._retry_config.max_attempts + 1):
            try:
                return await self._fetch_all_data()
            except QustodioConnectionError as err:
                last_exception = err
                if not self._should_retry(err, attempt):
                    raise
                _LOGGER.debug(
                    "Transient error fetching data (attempt %d/%d): %s",
                    attempt,
                    self._retry_config.max_attempts,
                    err,
                )
                await self._retry_delay(attempt)
        if last_exception:
            raise last_exception
        raise QustodioConnectionError("Data fetch failed after all retry attempts")

    async def _fetch_all_data(self) -> CoordinatorData:
        """Fetch account, devices, and profiles and assemble CoordinatorData.

        Raises:
            QustodioAuthenticationError: Authentication failed
            QustodioConnectionError: Network/connection issues
            QustodioAPIError: API returned unexpected error
            QustodioDataError: Response missing expected data
        """
        try:
            session = await self._get_session()
            headers = {
                "Authorization": f"Bearer {self._access_token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            }
            await self._fetch_account_info(session, headers)
            devices_raw = await self._fetch_devices(session, headers)
            profiles_data = await self._fetch_profiles(session, headers)

            # Process each profile
            dow = RULES_WEEKDAY_CODES[dt_util.now().weekday()]
            profiles_dict: dict[str, ProfileData] = {}
            for profile in profiles_data:
                if "id" not in profile or "name" not in profile:
                    _LOGGER.warning("Profile missing required fields, skipping")
                    continue
                ctx = ProfileContext(session=session, headers=headers, profile=profile, devices=devices_raw, dow=dow)
                profile_data = await self._process_profile(ctx)
                profiles_dict[str(profile_data["id"])] = ProfileData.from_api_response(profile_data)
            devices_dict: dict[str, DeviceData] = {}
            for device_id, device_data in devices_raw.items():
                devices_dict[str(device_id)] = DeviceData.from_api_response(device_data)
            return CoordinatorData(profiles=profiles_dict, devices=devices_dict)
        except (
            QustodioAuthenticationError,
            QustodioConnectionError,
            QustodioRateLimitError,
            QustodioAPIError,
            QustodioDataError,
        ):
            raise
        except asyncio.TimeoutError as err:
            _LOGGER.debug("Timeout getting data from Qustodio API")
            raise QustodioConnectionError("Connection timeout while fetching data") from err
        except aiohttp.ClientError as err:
            _LOGGER.debug("Connection error getting data from Qustodio API: %s", err)
            raise QustodioConnectionError(f"Connection error while fetching data: {err}") from err
        except Exception as err:
            _LOGGER.error("Unexpected error getting data from Qustodio API: %s", err)
            raise QustodioAPIError(f"Unexpected error while fetching data: {err}") from err

    async def _ensure_account_info(self) -> None:
        """Ensure account_id/account_uid are populated (needed for v2 endpoints).

        login() establishes tokens but does not fetch the account record, so
        account_uid may be unset when a write method is called directly.
        """
        await self.login()
        if self._account_uid:
            return
        session = await self._get_session()
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }
        await self._fetch_account_info(session, headers)

    async def _authenticated_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        """Perform an authenticated request and map errors to exceptions.

        Args:
            method: HTTP method (GET/POST/DELETE).
            url: Fully-qualified request URL.
            params: Optional query parameters.
            json_body: Optional JSON request body.

        Returns:
            Parsed JSON (dict/list), or None for empty/204 responses.

        Raises:
            QustodioAuthenticationError: 401 response.
            QustodioRateLimitError: 429 response.
            QustodioAPIError: 5xx or unexpected status / unexpected error.
            QustodioConnectionError: Network/timeout failure.
        """
        await self.login()
        session = await self._get_session()
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json",
        }
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            async with session.request(method, url, headers=headers, params=params, json=json_body) as response:
                if response.status == 401:
                    raise QustodioAuthenticationError("Authentication failed")
                if response.status == 429:
                    raise QustodioRateLimitError("Rate limit exceeded")
                if response.status >= 500:
                    raise QustodioAPIError(f"Server error: {response.status}", status_code=response.status)
                if response.status == 204:
                    return None
                if response.status not in (200, 201):
                    text = await response.text()
                    raise QustodioAPIError(
                        f"Unexpected status code {response.status}: {text}",
                        status_code=response.status,
                    )
                try:
                    return await response.json()
                except aiohttp.ContentTypeError, ValueError:
                    return None
        except (
            QustodioAuthenticationError,
            QustodioConnectionError,
            QustodioRateLimitError,
            QustodioAPIError,
            QustodioDataError,
        ):
            raise
        except asyncio.TimeoutError as err:
            _LOGGER.debug("Timeout on %s %s", method, url)
            raise QustodioConnectionError(f"Connection timeout for {method} {url}") from err
        except aiohttp.ClientError as err:
            _LOGGER.debug("Connection error on %s %s: %s", method, url, err)
            raise QustodioConnectionError(f"Connection error for {method} {url}: {err}") from err
        except Exception as err:
            _LOGGER.error("Unexpected error on %s %s: %s", method, url, err)
            raise QustodioAPIError(f"Unexpected error for {method} {url}: {err}") from err

    async def get_hourly_summary(self, profile_uid: str, day: date) -> list[dict[str, Any]]:
        """Return a profile's hourly screen time for one local day.

        Args:
            profile_uid: Profile UUID (not the numeric ID).
            day: The profile's local day.

        Returns:
            Hourly entries (UTC ``datetime``, ``screen_time_seconds``, default and per-routine seconds).

        Raises:
            QustodioDataError: The response wasn't a list.
        """
        await self._ensure_account_info()
        url = f"{self._profile_v2_base(profile_uid)}/summary_hourly"
        result = await self._authenticated_request("GET", url, params={"date": day.isoformat()})
        if not isinstance(result, list):
            raise QustodioDataError(f"Unexpected hourly summary response: {result}")
        return result

    async def get_app_usage(self, profile_uid: str, min_date: date, max_date: date) -> dict[str, Any]:
        """Get per-app usage data for a profile.

        Args:
            profile_uid: Profile UUID (not the numeric ID)
            min_date: Start date for usage data
            max_date: End date for usage data

        Returns:
            Dict with 'items' (list of apps) and 'questionable_count'

        Raises:
            QustodioAuthenticationError: Authentication failed
            QustodioConnectionError: Network/connection issues
            QustodioAPIError: API returned unexpected error
            QustodioDataError: Response missing expected data
        """
        _LOGGER.debug("Getting app usage for profile %s from %s to %s", profile_uid, min_date, max_date)

        try:
            await self.login()
            session = await self._get_session()
            headers = {
                "Authorization": f"Bearer {self._access_token}",
                "Accept": "application/json",
            }
            if not self._account_uid:
                raise QustodioDataError("Account UID not available")
            endpoint = f"/v2/accounts/{self._account_uid}/profiles/{profile_uid}/summary/domains-and-apps"
            params = {
                "min_date": min_date.isoformat(),
                "max_date": max_date.isoformat(),
            }
            async with session.get(
                f"https://api.qustodio.com{endpoint}",
                headers=headers,
                params=params,
            ) as response:
                if response.status == 401:
                    raise QustodioAuthenticationError("Authentication failed")
                if response.status == 429:
                    raise QustodioRateLimitError("Rate limit exceeded")
                if response.status >= 500:
                    raise QustodioAPIError(f"Server error: {response.status}", status_code=response.status)
                if response.status != 200:
                    text = await response.text()
                    raise QustodioAPIError(
                        f"Unexpected status code {response.status}: {text}",
                        status_code=response.status,
                    )
                data = await response.json()
                if not isinstance(data, dict) or "items" not in data:
                    raise QustodioDataError(f"Invalid response format from app usage endpoint: {data}")
                _LOGGER.debug("Retrieved %d apps for profile %s", len(data.get("items", [])), profile_uid)
                return data
        except (
            QustodioAuthenticationError,
            QustodioConnectionError,
            QustodioRateLimitError,
            QustodioAPIError,
            QustodioDataError,
        ):
            raise
        except asyncio.TimeoutError as err:
            _LOGGER.debug("Timeout getting app usage from Qustodio API")
            raise QustodioConnectionError("Connection timeout while fetching app usage") from err
        except aiohttp.ClientError as err:
            _LOGGER.debug("Connection error getting app usage: %s", err)
            raise QustodioConnectionError(f"Connection error while fetching app usage: {err}") from err
        except Exception as err:
            _LOGGER.error("Unexpected error getting app usage: %s", err)
            raise QustodioAPIError(f"Unexpected error while fetching app usage: {err}") from err
