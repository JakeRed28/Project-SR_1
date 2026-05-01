import argparse
import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import requests
from dotenv import load_dotenv


AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE_URL = "https://api.spotify.com/v1"
DEFAULT_REDIRECT_URI = "http://127.0.0.1:3000"
TOKEN_CACHE_PATH = Path(".spotify_token.json")
DEFAULT_REPORT_PATH = "playlist_report.txt"
PLAYLIST_SCOPES = [
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
]


class SpotifyAPIError(RuntimeError):
    """Raised when Spotify returns an unsuccessful response."""


class AuthorizationHTTPServer(HTTPServer):
    def __init__(self, server_address: tuple[str, int], expected_state: str) -> None:
        super().__init__(server_address, AuthorizationCallbackHandler)
        self.expected_state = expected_state
        self.authorization_code: str | None = None
        self.auth_error: str | None = None


class AuthorizationCallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        received_state = query.get("state", [None])[0]

        if received_state != self.server.expected_state:
            self.server.auth_error = "The Spotify login state did not match."
            self._send_html(400, "Spotify login failed. You can close this window.")
            return

        if "error" in query:
            self.server.auth_error = query["error"][0]
            self._send_html(400, "Spotify login was cancelled. You can close this window.")
            return

        code = query.get("code", [None])[0]
        if not code:
            self.server.auth_error = "Spotify did not return an authorization code."
            self._send_html(400, "Spotify login failed. You can close this window.")
            return

        self.server.authorization_code = code
        self._send_html(200, "Spotify login worked. You can close this window.")

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_html(self, status_code: int, message: str) -> None:
        body = f"""
        <!doctype html>
        <html lang="en">
          <head><meta charset="utf-8"><title>Spotify Login</title></head>
          <body><p>{message}</p></body>
        </html>
        """.encode("utf-8")

        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        redirect_uri: str = DEFAULT_REDIRECT_URI,
        access_token: str | None = None,
        refresh_token: str | None = None,
        token_expires_at: float = 0.0,
        token_scope: str = "",
        token_cache_path: Path = TOKEN_CACHE_PATH,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_expires_at = token_expires_at
        self._token_scope = token_scope
        self._token_cache_path = token_cache_path

    @classmethod
    def from_env(cls) -> "SpotifyClient":
        client_id, client_secret, redirect_uri = load_spotify_config()
        return cls(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)

    @classmethod
    def from_user_login(
        cls,
        scopes: list[str],
        *,
        force_login: bool = False,
        open_browser: bool = True,
    ) -> "SpotifyClient":
        client_id, client_secret, redirect_uri = load_spotify_config()
        scope_text = " ".join(scopes)

        if not force_login:
            cached_token = load_token_cache()
            if cached_token and scopes_are_granted(cached_token.get("scope", ""), scopes):
                return cls(
                    client_id=client_id,
                    client_secret=client_secret,
                    redirect_uri=redirect_uri,
                    access_token=cached_token.get("access_token"),
                    refresh_token=cached_token.get("refresh_token"),
                    token_expires_at=float(cached_token.get("expires_at", 0.0)),
                    token_scope=cached_token.get("scope", ""),
                )

        client = cls(client_id=client_id, client_secret=client_secret, redirect_uri=redirect_uri)
        token_data = client.authorize_user(scope_text, open_browser=open_browser)
        client._apply_token_data(token_data, fallback_scope=scope_text)
        client._save_token_cache()
        return client

    def authorize_user(self, scope: str, *, open_browser: bool = True) -> dict[str, Any]:
        parsed_redirect = urlparse(self.redirect_uri)
        if parsed_redirect.scheme not in {"http", "https"}:
            raise RuntimeError("SPOTIFY_REDIRECT_URI must start with http:// or https://.")
        if not parsed_redirect.hostname or not parsed_redirect.port:
            raise RuntimeError(
                "SPOTIFY_REDIRECT_URI must include host and port, "
                f"for example {DEFAULT_REDIRECT_URI}."
            )

        state = secrets.token_urlsafe(32)
        auth_params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "scope": scope,
            "state": state,
        }
        auth_url = f"{AUTHORIZE_URL}?{urlencode(auth_params)}"

        callback_server = AuthorizationHTTPServer(
            (parsed_redirect.hostname, parsed_redirect.port),
            expected_state=state,
        )
        callback_server.timeout = 180

        print("Opening Spotify login in your browser.")
        print(f"If it does not open, paste this URL into your browser:\n{auth_url}\n")
        if open_browser:
            webbrowser.open(auth_url)

        callback_server.handle_request()
        callback_server.server_close()

        if callback_server.auth_error:
            raise RuntimeError(callback_server.auth_error)
        if not callback_server.authorization_code:
            raise RuntimeError("Timed out waiting for Spotify login.")

        return self._exchange_authorization_code(callback_server.authorization_code)

    def get_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token

        if self._refresh_token:
            token_data = self._refresh_user_token()
            self._apply_token_data(token_data, fallback_scope=self._token_scope)
            self._save_token_cache()
            return self._access_token or ""

        token_data = self._get_client_credentials_token()
        self._apply_token_data(token_data)
        return self._access_token or ""

    def request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = endpoint if endpoint.startswith("http") else f"{API_BASE_URL}{endpoint}"
        response = requests.request(
            method,
            url,
            headers={"Authorization": f"Bearer {self.get_access_token()}"},
            params=params,
            json=json_body,
            timeout=15,
        )

        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "unknown")
            raise SpotifyAPIError(f"Spotify rate limit hit. Retry after: {retry_after}")

        self._raise_for_spotify_error(response)
        return response.json() if response.content else {}

    def search(
        self,
        query: str,
        search_type: str = "track",
        *,
        limit: int = 5,
        market: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"q": query, "type": search_type, "limit": limit}
        if market:
            params["market"] = market
        return self.request("GET", "/search", params=params)

    def get_track(self, track_id: str, *, market: str | None = None) -> dict[str, Any]:
        params = {"market": market} if market else None
        return self.request("GET", f"/tracks/{track_id}", params=params)

    def get_artist(self, artist_id: str) -> dict[str, Any]:
        return self.request("GET", f"/artists/{artist_id}")

    def get_album(self, album_id: str, *, market: str | None = None) -> dict[str, Any]:
        params = {"market": market} if market else None
        return self.request("GET", f"/albums/{album_id}", params=params)

    def get_current_user_profile(self) -> dict[str, Any]:
        return self.request("GET", "/me")

    def get_current_user_id(self) -> str:
        profile = self.get_current_user_profile()
        user_id = profile.get("id")
        if not user_id:
            raise SpotifyAPIError("Spotify did not return the current user's ID.")
        return user_id

    def get_current_user_playlists(self) -> list[dict[str, Any]]:
        playlists: list[dict[str, Any]] = []
        next_url: str | None = "/me/playlists"
        params: dict[str, Any] | None = {"limit": 50, "offset": 0}

        while next_url:
            page = self.request("GET", next_url, params=params)
            playlists.extend(page.get("items", []))
            next_url = page.get("next")
            params = None

        return playlists

    def get_owned_current_user_playlists(self) -> list[dict[str, Any]]:
        current_user_id = self.get_current_user_id()
        playlists = self.get_current_user_playlists()
        return [
            playlist
            for playlist in playlists
            if playlist.get("owner", {}).get("id") == current_user_id
        ]

    def get_playlist_items(
        self,
        playlist_id: str,
        *,
        market: str | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = f"/playlists/{playlist_id}/items"
        params: dict[str, Any] | None = {
            "limit": 100,
            "offset": 0,
            "additional_types": "track,episode",
        }
        if market:
            params["market"] = market

        while next_url:
            page = self.request("GET", next_url, params=params)
            items.extend(page.get("items", []))
            next_url = page.get("next")
            params = None

        return items

    def get_current_user_saved_tracks(
        self,
        *,
        market: str | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: str | None = "/me/tracks"
        params: dict[str, Any] | None = {"limit": 50, "offset": 0}
        if market:
            params["market"] = market

        while next_url:
            page = self.request("GET", next_url, params=params)
            items.extend(page.get("items", []))
            next_url = page.get("next")
            params = None

        return items

    def get_liked_songs_collection(
        self,
        *,
        market: str | None = None,
    ) -> dict[str, Any]:
        profile = self.get_current_user_profile()
        owner_id = profile.get("id") or "current-user"
        owner_name = profile.get("display_name") or owner_id
        items = [
            simplify_playlist_item(item)
            for item in self.get_current_user_saved_tracks(market=market)
        ]

        return {
            "name": "Liked Songs",
            "id": "liked-songs",
            "type": "library",
            "is_library": True,
            "owner": {
                "id": owner_id,
                "display_name": owner_name,
            },
            "public": False,
            "collaborative": False,
            "external_urls": {},
            "tracks": {"total": len(items)},
            "items": items,
            "items_error": None,
        }

    def get_owned_current_user_playlists_with_tracks(
        self,
        *,
        market: str | None = None,
        include_liked_songs: bool = True,
    ) -> list[dict[str, Any]]:
        playlists = self.get_owned_current_user_playlists()
        for playlist in playlists:
            try:
                playlist["items"] = [
                    simplify_playlist_item(item)
                    for item in self.get_playlist_items(playlist["id"], market=market)
                ]
                playlist["items_error"] = None
            except SpotifyAPIError as error:
                playlist["items"] = []
                playlist["items_error"] = str(error)

        if include_liked_songs:
            playlists.append(self.get_liked_songs_collection(market=market))

        return playlists

    def get_current_user_playlists_with_tracks(
        self,
        *,
        market: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.get_owned_current_user_playlists_with_tracks(market=market)

    def _get_client_credentials_token(self) -> dict[str, Any]:
        response = requests.post(
            TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "client_credentials"},
            auth=(self.client_id, self.client_secret),
            timeout=15,
        )
        self._raise_for_spotify_error(response)
        return response.json()

    def _exchange_authorization_code(self, authorization_code: str) -> dict[str, Any]:
        response = requests.post(
            TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "authorization_code",
                "code": authorization_code,
                "redirect_uri": self.redirect_uri,
            },
            auth=(self.client_id, self.client_secret),
            timeout=15,
        )
        self._raise_for_spotify_error(response)
        return response.json()

    def _refresh_user_token(self) -> dict[str, Any]:
        response = requests.post(
            TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            },
            auth=(self.client_id, self.client_secret),
            timeout=15,
        )
        self._raise_for_spotify_error(response)
        return response.json()

    def _apply_token_data(
        self,
        token_data: dict[str, Any],
        *,
        fallback_scope: str = "",
    ) -> None:
        self._access_token = token_data["access_token"]
        self._refresh_token = token_data.get("refresh_token", self._refresh_token)
        self._token_scope = token_data.get("scope", fallback_scope)
        self._token_expires_at = time.time() + int(token_data["expires_in"]) - 60

    def _save_token_cache(self) -> None:
        if not self._refresh_token:
            return

        self._token_cache_path.write_text(
            json.dumps(
                {
                    "access_token": self._access_token,
                    "refresh_token": self._refresh_token,
                    "expires_at": self._token_expires_at,
                    "scope": self._token_scope,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _raise_for_spotify_error(response: requests.Response) -> None:
        if response.ok:
            return

        try:
            body = response.json()
        except ValueError:
            body = response.text

        raise SpotifyAPIError(f"Spotify API error {response.status_code}: {body}")


def load_spotify_config() -> tuple[str, str, str]:
    load_dotenv()

    client_id = os.getenv("SPOTIFY_CLIENT_ID")
    client_secret = os.getenv("SPOTIFY_CLIENT_SECRET")
    redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT_URI)

    if not client_id or not client_secret:
        raise RuntimeError(
            "Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in a .env file."
        )

    return client_id, client_secret, redirect_uri


def load_token_cache() -> dict[str, Any] | None:
    if not TOKEN_CACHE_PATH.exists():
        return None

    try:
        return json.loads(TOKEN_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def scopes_are_granted(granted_scope: str, required_scopes: list[str]) -> bool:
    granted = set(granted_scope.split())
    return set(required_scopes).issubset(granted)


def print_track_results(data: dict[str, Any]) -> None:
    tracks = data.get("tracks", {}).get("items", [])
    if not tracks:
        print("No tracks found.")
        return

    for index, track in enumerate(tracks, start=1):
        artists = ", ".join(artist["name"] for artist in track["artists"])
        print(f"{index}. {track['name']} - {artists}")
        print(f"   ID: {track['id']}")
        print(f"   URL: {track['external_urls']['spotify']}")


def print_playlist_results(playlists: list[dict[str, Any]]) -> None:
    if not playlists:
        print("No lists found.")
        return

    print(f"Found {len(playlists)} lists.\n")
    for index, playlist in enumerate(playlists, start=1):
        owner_name = playlist.get("owner", {}).get("display_name") or "Unknown owner"
        saved_items = playlist.get("items")
        track_total = len(saved_items) if isinstance(saved_items, list) else playlist.get("tracks", {}).get("total", 0)
        playlist_url = playlist.get("external_urls", {}).get("spotify", "")
        visibility = playlist_visibility(playlist)

        print(f"{index}. {playlist['name']} ({track_total} tracks)")
        print(f"   Owner: {owner_name} | {visibility}")
        print(f"   ID: {playlist['id']}")
        if playlist_url:
            print(f"   URL: {playlist_url}")
        if playlist.get("items_error"):
            print("   Tracks: unavailable from Spotify for this playlist")


def print_playlist_results_with_tracks(
    playlists: list[dict[str, Any]],
    *,
    tracks_preview: int,
) -> None:
    print_playlist_results(playlists)

    if tracks_preview == 0:
        return

    print("\nTracks preview:")
    for playlist in playlists:
        items = playlist.get("items", [])
        if not items or playlist.get("items_error"):
            continue

        print(f"\n{playlist['name']}")
        preview_items = items if tracks_preview < 0 else items[:tracks_preview]
        for index, item in enumerate(preview_items, start=1):
            artists = ", ".join(item.get("artists", [])) or "Unknown artist"
            item_type = item.get("type", "track")
            print(f"   {index}. {item['name']} - {artists} [{item_type}]")

        hidden_count = len(items) - len(preview_items)
        if hidden_count > 0:
            print(f"   ... {hidden_count} more")


def playlist_visibility(playlist: dict[str, Any]) -> str:
    if is_library_collection(playlist):
        return "library"
    if playlist.get("collaborative"):
        return "collaborative"
    if playlist.get("public"):
        return "public"
    return "private"


def is_library_collection(playlist: dict[str, Any]) -> bool:
    return bool(playlist.get("is_library"))


def simplify_playlist_item(item: dict[str, Any]) -> dict[str, Any]:
    spotify_item = item.get("track") or item.get("item")
    if not spotify_item:
        return {
            "type": "unavailable",
            "name": "Unavailable item",
            "artists": [],
            "album": None,
            "id": None,
            "uri": None,
            "url": None,
            "added_at": item.get("added_at"),
            "added_by": item.get("added_by", {}).get("id"),
        }

    item_type = spotify_item.get("type", "track")
    if item_type == "episode":
        artists = [spotify_item.get("show", {}).get("name", "Unknown show")]
        album = spotify_item.get("show", {}).get("name")
    else:
        artists = [artist["name"] for artist in spotify_item.get("artists", [])]
        album = spotify_item.get("album", {}).get("name")

    return {
        "type": item_type,
        "name": spotify_item.get("name", "Unknown title"),
        "artists": artists,
        "album": album,
        "id": spotify_item.get("id"),
        "uri": spotify_item.get("uri"),
        "url": spotify_item.get("external_urls", {}).get("spotify"),
        "added_at": item.get("added_at"),
        "added_by": item.get("added_by", {}).get("id"),
        "is_local": spotify_item.get("is_local", False),
    }


def save_playlists(path: str, playlists: list[dict[str, Any]]) -> None:
    Path(path).write_text(json.dumps(playlists, indent=2), encoding="utf-8")
    print(f"\nSaved playlist data to {path}")


def save_playlist_report(path: str, playlists: list[dict[str, Any]]) -> None:
    Path(path).write_text(build_playlist_report(playlists), encoding="utf-8")
    print(f"Saved playlist report to {path}")


def build_playlist_report(playlists: list[dict[str, Any]]) -> str:
    library_collections = [
        playlist for playlist in playlists if is_library_collection(playlist)
    ]
    owned_playlists = [
        playlist for playlist in playlists if not is_library_collection(playlist)
    ]
    accessible_lists = [
        playlist for playlist in playlists if not playlist.get("items_error")
    ]
    inaccessible_lists = [
        playlist for playlist in playlists if playlist.get("items_error")
    ]
    listed_items_total = sum(
        len(playlist.get("items", [])) for playlist in accessible_lists
    )

    lines = [
        "Spotify Playlist Report",
        f"Generated at: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "Summary",
        f"Lists in report: {len(playlists)}",
        f"Owned playlists found: {len(owned_playlists)}",
        f"Library collections included: {len(library_collections)}",
        f"Accessible lists: {len(accessible_lists)}",
        f"Inaccessible lists: {len(inaccessible_lists)}",
        f"Songs/episodes listed: {listed_items_total}",
        "",
    ]

    lines.extend(build_inaccessible_playlists_section(inaccessible_lists))
    lines.extend(build_playlist_details_section(playlists))
    return "\n".join(lines).rstrip() + "\n"


def build_inaccessible_playlists_section(
    playlists: list[dict[str, Any]],
) -> list[str]:
    lines = ["Inaccessible Lists"]
    if not playlists:
        lines.append("None")
        lines.append("")
        return lines

    for index, playlist in enumerate(playlists, start=1):
        lines.append(f"{index}. {playlist['name']}")
        lines.extend(format_playlist_metadata(playlist, indent="   "))
        lines.append("   Tracks listed: unavailable")
        lines.append("   Songs: not accessible from Spotify for this playlist")
        lines.append("")

    return lines


def build_playlist_details_section(playlists: list[dict[str, Any]]) -> list[str]:
    lines = ["Lists"]
    if not playlists:
        lines.append("None")
        return lines

    for index, playlist in enumerate(playlists, start=1):
        items = playlist.get("items", [])
        lines.append(f"{index}. {playlist['name']}")
        lines.extend(format_playlist_metadata(playlist, indent="   "))

        if playlist.get("items_error"):
            lines.append("   Status: not accessible")
            lines.append("   Tracks listed: unavailable")
            lines.append("   Songs: not accessible from Spotify for this playlist")
            lines.append("")
            continue

        lines.append("   Status: accessible")
        lines.append(f"   Tracks listed: {len(items)}")
        lines.append("   Songs:")
        if not items:
            lines.append("      None")
        else:
            for item_index, item in enumerate(items, start=1):
                lines.extend(format_playlist_item(item_index, item, indent="      "))
        lines.append("")

    return lines


def format_playlist_metadata(playlist: dict[str, Any], *, indent: str) -> list[str]:
    owner_name = playlist.get("owner", {}).get("display_name") or "Unknown owner"
    playlist_url = playlist.get("external_urls", {}).get("spotify", "")

    lines = [
        f"{indent}Owner: {owner_name}",
        f"{indent}Visibility: {playlist_visibility(playlist)}",
        f"{indent}ID: {playlist['id']}",
    ]
    if playlist_url:
        lines.append(f"{indent}URL: {playlist_url}")
    return lines


def format_playlist_item(
    index: int,
    item: dict[str, Any],
    *,
    indent: str,
) -> list[str]:
    artists = ", ".join(item.get("artists", [])) or "Unknown artist"
    lines = [f"{indent}{index}. {item['name']} - {artists}"]

    optional_fields = [
        ("Album", item.get("album")),
        ("Type", item.get("type")),
        ("ID", item.get("id")),
        ("URI", item.get("uri")),
        ("URL", item.get("url")),
        ("Added at", item.get("added_at")),
        ("Added by", item.get("added_by")),
    ]
    for label, value in optional_fields:
        if value:
            lines.append(f"{indent}   {label}: {value}")

    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description="Call the Spotify Web API.")
    parser.add_argument("query", nargs="?", help="Search text, for example: Daft Punk")
    parser.add_argument(
        "--type",
        default="track",
        choices=["album", "artist", "playlist", "track", "show", "episode", "audiobook"],
        help="Spotify item type to search for.",
    )
    parser.add_argument("--limit", type=int, default=5, help="Number of search results.")
    parser.add_argument("--market", default=None, help="Optional market, for example ES or US.")
    parser.add_argument(
        "--my-playlists",
        action="store_true",
        help="Log in as a Spotify user and list playlists owned by you.",
    )
    parser.add_argument(
        "--force-login",
        action="store_true",
        help="Ignore the saved user token and ask Spotify to log in again.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the Spotify login URL instead of opening the browser.",
    )
    parser.add_argument(
        "--output",
        help="Optional JSON file path where playlist data should be saved.",
    )
    parser.add_argument(
        "--include-tracks",
        action="store_true",
        help="Fetch every song or episode inside each playlist and Liked Songs.",
    )
    parser.add_argument(
        "--skip-liked-songs",
        action="store_true",
        help="Do not include the Liked Songs library collection.",
    )
    parser.add_argument(
        "--tracks-preview",
        type=int,
        default=5,
        help="Songs to print per playlist when --include-tracks is used. Use -1 for all, 0 for none.",
    )
    parser.add_argument(
        "--report-output",
        default=DEFAULT_REPORT_PATH,
        help="Text report path generated when --include-tracks is used.",
    )
    args = parser.parse_args()

    if args.my_playlists:
        spotify = SpotifyClient.from_user_login(
            PLAYLIST_SCOPES,
            force_login=args.force_login,
            open_browser=not args.no_browser,
        )
        if args.include_tracks:
            playlists = spotify.get_owned_current_user_playlists_with_tracks(
                market=args.market,
                include_liked_songs=not args.skip_liked_songs,
            )
            print_playlist_results_with_tracks(
                playlists,
                tracks_preview=args.tracks_preview,
            )
            save_playlist_report(args.report_output, playlists)
        else:
            playlists = spotify.get_owned_current_user_playlists()
            print_playlist_results(playlists)
        if args.output:
            save_playlists(args.output, playlists)
        return

    if not args.query:
        parser.error("Provide a search query or use --my-playlists.")

    spotify = SpotifyClient.from_env()
    results = spotify.search(
        args.query,
        search_type=args.type,
        limit=args.limit,
        market=args.market,
    )

    if args.type == "track":
        print_track_results(results)
    else:
        print(results)


if __name__ == "__main__":
    main()
