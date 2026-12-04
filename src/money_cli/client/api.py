from urllib.parse import urlsplit

from money_cli import __version__
from money_cli.auth.store import get_valid_token, needs_refresh
from money_cli.config.constants import EXIT_ERROR, EXIT_PRO_REQUIRED, UPGRADE_URL
from money_cli.config.settings import get_server_url, get_tokens


class AuthRequired(Exception):
    """Raised when the user is not authenticated."""

    def __init__(self) -> None:
        super().__init__("Not authenticated. Run 'money auth login' first.")


class APIError(Exception):
    """Raised when the API returns a non-success response."""

    exit_code = EXIT_ERROR

    def __init__(self, status_code: int, error: str, message: str) -> None:
        self.status_code = status_code
        self.error = error
        self.message = message
        super().__init__(message)


class ProRequired(APIError):
    """Raised when the account has no Money by Checkr Pro access (HTTP 402)."""

    exit_code = EXIT_PRO_REQUIRED

    def __init__(self, upgrade_url: str = UPGRADE_URL) -> None:
        super().__init__(
            402,
            "pro_required",
            f"The CLI and MCP server need Money by Checkr Pro. Upgrade or start a free trial at {upgrade_url}",
        )


def _upgrade_url(server_url: str) -> str:
    """Subscription page of the web app paired with the API host: api.X -> app.X, api-dev.X -> app-dev.X."""
    label, _, domain = (urlsplit(server_url).hostname or "").partition(".")
    if label in ("api", "api-dev") and domain:
        return f"https://{label.replace('api', 'app', 1)}.{domain}/settings/subscription"
    return UPGRADE_URL


class NetworkError(Exception):
    """Raised when the API is unreachable (DNS, timeout, connection refused, etc.)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


def _build_transactions_params(
    *,
    from_date: str,
    to_date: str | None,
    categories: str | None,
    transaction_type: str | None,
    account_ids: str | None,
    min_amount: str | None,
    max_amount: str | None,
    merchant: str | None,
    sort_by: str,
    sort_order: str,
) -> dict[str, str | int]:
    """Shared query-param builder for /v2/users/transactions and its /export sibling."""
    params: dict[str, str | int] = {
        "transacted_at_from": from_date,
        "sort_by": sort_by,
        "sort_order": sort_order,
    }
    if to_date:
        params["transacted_at_to"] = to_date
    if categories:
        params["categories"] = categories
    if transaction_type:
        params["transaction_type"] = transaction_type.upper()
    if account_ids:
        params["account_ids"] = account_ids
    if min_amount is not None:
        params["min_amount"] = min_amount
    if max_amount is not None:
        params["max_amount"] = max_amount
    if merchant:
        params["merchant"] = merchant
    return params


class TruvClient:
    def __init__(self) -> None:
        # httpx is the heaviest import in the CLI; deferring it keeps `--help` fast.
        import httpx

        self._server_url = get_server_url()
        self._client = httpx.Client(
            base_url=self._server_url,
            timeout=30.0,
            headers={"User-Agent": f"checkrmoney/{__version__}"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _get_access_token(self) -> str:
        """Get a valid access token, refreshing if needed."""
        from money_cli.auth.oauth import refresh_tokens

        if needs_refresh():
            new_token = refresh_tokens(self._server_url)
            if new_token:
                return new_token

        token = get_valid_token()
        if token:
            return token

        tokens = get_tokens()
        if tokens:
            new_token = refresh_tokens(self._server_url)
            if new_token:
                return new_token

        raise AuthRequired

    def _send(self, method: str, path: str, token: str, **kwargs: object):
        import httpx

        try:
            return self._client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token}"},
                **kwargs,
            )
        except httpx.RequestError as e:
            raise NetworkError(f"Network error: {e}") from e

    def _send_with_auth(self, method: str, path: str, **kwargs: object):
        """Send an authenticated request, retrying once on 401. Raises on >=400."""
        from money_cli.auth.oauth import refresh_tokens

        token = self._get_access_token()
        resp = self._send(method, path, token, **kwargs)

        if resp.status_code == 401:
            new_token = refresh_tokens(self._server_url)
            if new_token:
                resp = self._send(method, path, new_token, **kwargs)

        if resp.status_code == 401:
            raise AuthRequired

        if resp.status_code == 402:
            raise ProRequired(_upgrade_url(self._server_url))

        if resp.status_code >= 400:
            error = "api_error"
            message = resp.text
            try:
                body = resp.json()
                message = body.get("detail", body.get("message", resp.text))
                error = body.get("error", f"http_{resp.status_code}")
            except Exception:
                pass
            raise APIError(resp.status_code, error, message)

        return resp

    def _request(self, method: str, path: str, **kwargs: object) -> dict:
        """Make an authenticated API request expecting a JSON body."""
        return self._send_with_auth(method, path, **kwargs).json()

    def _request_bytes(self, method: str, path: str, **kwargs: object) -> bytes:
        """Make an authenticated API request expecting raw bytes (e.g. CSV export)."""
        return self._send_with_auth(method, path, **kwargs).content

    # ── User ──

    def get_user(self) -> dict:
        return self._request("GET", "/v1/user")

    # ── Links ──

    def get_links(self) -> dict:
        return self._request("GET", "/v1/links")

    # ── Financial data (v2) ──

    def get_balances(self) -> dict:
        return self._request("GET", "/v2/links/balances")

    def get_liabilities(self) -> dict:
        return self._request("GET", "/v2/links/liabilities")

    def get_transactions(
        self,
        *,
        from_date: str,
        to_date: str | None = None,
        categories: str | None = None,
        transaction_type: str | None = None,
        account_ids: str | None = None,
        min_amount: str | None = None,
        max_amount: str | None = None,
        merchant: str | None = None,
        sort_by: str = "date",
        sort_order: str = "desc",
        page: int | None = None,
        page_size: int = 500,
    ) -> dict:
        params = _build_transactions_params(
            from_date=from_date,
            to_date=to_date,
            categories=categories,
            transaction_type=transaction_type,
            account_ids=account_ids,
            min_amount=min_amount,
            max_amount=max_amount,
            merchant=merchant,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        params["page_size"] = page_size
        if page is not None:
            params["page"] = page
        return self._request("GET", "/v2/users/transactions", params=params)

    def export_transactions_csv(
        self,
        *,
        from_date: str,
        to_date: str | None = None,
        categories: str | None = None,
        transaction_type: str | None = None,
        account_ids: str | None = None,
        min_amount: str | None = None,
        max_amount: str | None = None,
        merchant: str | None = None,
        sort_by: str = "date",
        sort_order: str = "desc",
    ) -> bytes:
        params = _build_transactions_params(
            from_date=from_date,
            to_date=to_date,
            categories=categories,
            transaction_type=transaction_type,
            account_ids=account_ids,
            min_amount=min_amount,
            max_amount=max_amount,
            merchant=merchant,
            sort_by=sort_by,
            sort_order=sort_order,
        )
        return self._request_bytes("GET", "/v2/users/transactions/export", params=params)

    def get_spending(self, **params: object) -> dict:
        return self._request("GET", "/v2/users/spending", params=params)

    def get_income(self, *, days: int = 90) -> dict:
        # Income endpoint has no v2 counterpart; stay on v1.
        return self._request("GET", "/v1/users/income", params={"days": days})

    def get_recurring(self, *, status: str = "active") -> dict:
        return self._request("GET", "/v2/users/recurring-transactions", params={"status": status})

    def get_balance_history(
        self,
        *,
        date_range: str = "3M",
        time_period: str = "week",
    ) -> dict:
        return self._request(
            "GET",
            "/v2/users/balance-history",
            params={"date_range": date_range, "time_period": time_period},
        )

    def get_link_report(self, link_id: str) -> dict:
        return self._request("GET", f"/v1/links/{link_id}/report")

    def get_bank_income_report(self, link_id: str) -> dict:
        return self._request("GET", f"/v1/links/{link_id}/income/transactions/reports")

    def get_insights(self) -> dict:
        return self._request("GET", "/v2/user/insights")
