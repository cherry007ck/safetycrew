"""Thin HTTP client for the controller, used by the monitor and the gateway."""

from __future__ import annotations

from typing import Any

import requests


class UpstreamError(RuntimeError):
    pass


class ControllerClient:
    def __init__(self, base_url: str, token: str, timeout: float = 3.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}

    def get(self, path: str, **params: Any) -> Any:
        try:
            response = self._session.get(
                f"{self.base_url}/{path.lstrip('/')}",
                headers=self._headers,
                params=params or None,
                timeout=self.timeout,
            )
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            raise UpstreamError(f"GET {path} failed: {exc.__class__.__name__}: {exc}") from exc

    def command(self, name: str, value: int) -> tuple[int, Any]:
        """Send an actuator command; returns (status_code, json body)."""
        try:
            response = self._session.post(
                f"{self.base_url}/actuator/{name}/command",
                headers=self._headers,
                json={"value": value},
                timeout=self.timeout,
            )
            try:
                body = response.json()
            except ValueError:
                body = {"error": response.text[:200]}
            return response.status_code, body
        except requests.RequestException as exc:
            raise UpstreamError(f"POST command {name} failed: {exc.__class__.__name__}") from exc

    def raw(self, method: str, path: str, headers: dict[str, str], params: Any, body: Any) -> requests.Response:
        return self._session.request(
            method=method,
            url=f"{self.base_url}/{path.lstrip('/')}",
            headers=headers,
            params=params,
            json=body,
            timeout=self.timeout,
        )
