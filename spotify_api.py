import argparse
import json
import os
import secrets
import time
import webbrowser
from collections import Counter, defaultdict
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
DEFAULT_RECOMMENDATION_PATH = "ai_recommendations.md"
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"
PLAYLIST_SCOPES = [
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
]
AI_RECOMMENDATION_SCOPES = PLAYLIST_SCOPES + ["user-top-read"]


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

    def get_artists(self, artist_ids: list[str]) -> dict[str, dict[str, Any]]:
        artists_by_id: dict[str, dict[str, Any]] = {}
        unique_artist_ids = list(dict.fromkeys(artist_id for artist_id in artist_ids if artist_id))

        for artist_id_chunk in chunked(unique_artist_ids, 50):
            data = self.request(
                "GET",
                "/artists",
                params={"ids": ",".join(artist_id_chunk)},
            )
            for artist in data.get("artists", []):
                if artist and artist.get("id"):
                    artists_by_id[artist["id"]] = artist

        return artists_by_id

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

    def get_current_user_top_artists(
        self,
        *,
        time_range: str,
    ) -> list[dict[str, Any]]:
        artists: list[dict[str, Any]] = []
        next_url: str | None = "/me/top/artists"
        params: dict[str, Any] | None = {
            "limit": 50,
            "offset": 0,
            "time_range": time_range,
        }

        while next_url:
            page = self.request("GET", next_url, params=params)
            artists.extend(page.get("items", []))
            next_url = page.get("next")
            params = None

        return artists

    def get_user_taste_metadata(self) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "top_artists_by_time_range": {},
            "top_artist_genres": [],
        }
        genre_counter: Counter[str] = Counter()

        for time_range in ["short_term", "medium_term", "long_term"]:
            try:
                artists = self.get_current_user_top_artists(time_range=time_range)
            except SpotifyAPIError as error:
                metadata["top_artists_by_time_range"][time_range] = {
                    "error": str(error),
                }
                continue

            simplified_artists = []
            for artist in artists:
                genres = artist.get("genres", [])
                genre_counter.update(genres)
                simplified_artists.append(
                    {
                        "name": artist.get("name"),
                        "genres": genres,
                        "popularity": artist.get("popularity"),
                        "url": artist.get("external_urls", {}).get("spotify"),
                    }
                )

            metadata["top_artists_by_time_range"][time_range] = simplified_artists

        metadata["top_artist_genres"] = genre_counter.most_common(60)
        return metadata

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

        self.enrich_playlists_with_artist_genres(playlists)
        return playlists

    def enrich_playlists_with_artist_genres(self, playlists: list[dict[str, Any]]) -> None:
        artist_ids = collect_artist_ids(playlists)
        if not artist_ids:
            return

        try:
            artists_by_id = self.get_artists(artist_ids)
        except SpotifyAPIError:
            return

        for playlist in playlists:
            for item in playlist.get("items", []):
                item_genres: set[str] = set()
                for artist_id in item.get("artist_ids", []):
                    item_genres.update(artists_by_id.get(artist_id, {}).get("genres", []))
                item["genres"] = sorted(item_genres)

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


def chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def collect_artist_ids(playlists: list[dict[str, Any]]) -> list[str]:
    artist_ids: list[str] = []
    for playlist in playlists:
        for item in playlist.get("items", []):
            artist_ids.extend(item.get("artist_ids", []))
    return list(dict.fromkeys(artist_ids))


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
            "artist_ids": [],
            "genres": [],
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
        artist_ids: list[str] = []
        album = spotify_item.get("show", {}).get("name")
    else:
        artist_entries = spotify_item.get("artists", [])
        artists = [artist["name"] for artist in artist_entries]
        artist_ids = [
            artist["id"]
            for artist in artist_entries
            if artist.get("id")
        ]
        album = spotify_item.get("album", {}).get("name")

    return {
        "type": item_type,
        "name": spotify_item.get("name", "Unknown title"),
        "artists": artists,
        "artist_ids": artist_ids,
        "genres": [],
        "album": album,
        "id": spotify_item.get("id"),
        "uri": spotify_item.get("uri"),
        "url": spotify_item.get("external_urls", {}).get("spotify"),
        "added_at": item.get("added_at"),
        "added_by": item.get("added_by", {}).get("id"),
        "is_local": spotify_item.get("is_local", False),
        "duration_ms": spotify_item.get("duration_ms"),
        "explicit": spotify_item.get("explicit"),
        "popularity": spotify_item.get("popularity"),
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

    if item.get("genres"):
        lines.append(f"{indent}   Genres: {', '.join(item['genres'])}")

    optional_fields = [
        ("Album", item.get("album")),
        ("Type", item.get("type")),
        ("Popularity", item.get("popularity")),
        ("Explicit", item.get("explicit")),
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


def load_openai_config(model_override: str | None = None) -> tuple[str, str]:
    load_dotenv()

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key or api_key == "your_openai_api_key_here":
        raise RuntimeError(
            "Set OPENAI_API_KEY in your .env file before using --ai-recommendations."
        )

    model = model_override or os.getenv("OPENAI_MODEL", DEFAULT_OPENAI_MODEL)
    return api_key, model


def build_music_profile(
    playlists: list[dict[str, Any]],
    *,
    max_tracks: int,
    taste_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    track_entries: dict[str, dict[str, Any]] = {}
    list_summaries: list[dict[str, Any]] = []
    overall_artists: Counter[str] = Counter()
    overall_genres: Counter[str] = Counter()

    for playlist in playlists:
        items = playlist.get("items", [])
        list_artists: Counter[str] = Counter()
        list_genres: Counter[str] = Counter()

        for item in items:
            artists = item.get("artists", [])
            genres = item.get("genres", [])
            list_artists.update(artists)
            overall_artists.update(artists)
            list_genres.update(genres)
            overall_genres.update(genres)
            merge_track_entry(track_entries, playlist, item)

        list_summaries.append(
            {
                "name": playlist.get("name"),
                "kind": "liked_songs" if is_library_collection(playlist) else "playlist",
                "visibility": playlist_visibility(playlist),
                "track_count": len(items),
                "top_artists": list_artists.most_common(12),
                "top_genres": list_genres.most_common(12),
            }
        )

    tracks = sorted(
        track_entries.values(),
        key=music_profile_track_score,
        reverse=True,
    )
    if max_tracks > 0:
        tracks = tracks[:max_tracks]

    return {
        "profile_notes": [
            "Tracks come from owned Spotify playlists and the Liked Songs library.",
            "Genres come from Spotify artist metadata when available.",
            "All lists are used for aggregate taste signals, while the tracks array is a ranked compact sample.",
            "Tone and mood should be inferred from track, artist, album, genre, and playlist context.",
            "Spotify audio files are not downloaded or analyzed.",
        ],
        "totals": {
            "lists": len(playlists),
            "owned_playlists": sum(
                1 for playlist in playlists if not is_library_collection(playlist)
            ),
            "library_collections": sum(
                1 for playlist in playlists if is_library_collection(playlist)
            ),
            "listed_items": sum(len(playlist.get("items", [])) for playlist in playlists),
            "unique_tracks_in_profile": len(tracks),
            "unique_tracks_available_before_limit": len(track_entries),
        },
        "top_artists": overall_artists.most_common(40),
        "top_genres": overall_genres.most_common(40),
        "spotify_taste_metadata": taste_metadata or {},
        "lists": list_summaries,
        "tracks": [compact_track_for_ai(track) for track in tracks],
    }


def merge_track_entry(
    track_entries: dict[str, dict[str, Any]],
    playlist: dict[str, Any],
    item: dict[str, Any],
) -> None:
    item_key = item.get("id") or f"{item.get('name')}::{','.join(item.get('artists', []))}"
    source_name = playlist.get("name", "Unknown list")
    is_liked_song = playlist.get("id") == "liked-songs"

    if item_key not in track_entries:
        track_entries[item_key] = {
            "name": item.get("name"),
            "artists": item.get("artists", []),
            "album": item.get("album"),
            "genres": item.get("genres", []),
            "type": item.get("type"),
            "id": item.get("id"),
            "uri": item.get("uri"),
            "url": item.get("url"),
            "popularity": item.get("popularity"),
            "explicit": item.get("explicit"),
            "duration_ms": item.get("duration_ms"),
            "sources": [],
            "source_count": 0,
            "in_liked_songs": False,
        }

    entry = track_entries[item_key]
    if source_name not in entry["sources"]:
        entry["sources"].append(source_name)
    entry["source_count"] = len(entry["sources"])
    entry["in_liked_songs"] = bool(entry["in_liked_songs"] or is_liked_song)
    entry["genres"] = sorted(set(entry.get("genres", [])) | set(item.get("genres", [])))


def music_profile_track_score(track: dict[str, Any]) -> float:
    score = float(track.get("source_count", 0)) * 4
    if track.get("in_liked_songs"):
        score += 6
    if isinstance(track.get("popularity"), int):
        score += track["popularity"] / 25
    if track.get("genres"):
        score += 1
    return score


def compact_track_for_ai(track: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": track.get("name"),
        "artists": track.get("artists", []),
        "album": track.get("album"),
        "genres": track.get("genres", []),
        "popularity": track.get("popularity"),
        "explicit": track.get("explicit"),
        "source_count": track.get("source_count"),
        "in_liked_songs": track.get("in_liked_songs"),
        "sources": track.get("sources", [])[:8],
        "url": track.get("url"),
    }


def build_recommendation_prompt(profile: dict[str, Any]) -> str:
    return (
        "Analyze this Spotify music profile and recommend tracks.\n\n"
        "The profile is compact JSON built from owned playlists and Liked Songs. "
        "Use the playlist names, repeated tracks, Liked Songs membership, artists, albums, "
        "Spotify top-artist genres when available, popularity values, explicit flags, and URLs. "
        "Infer tone, mood, energy, and use cases from metadata. Do not claim you listened to audio.\n\n"
        "Return a Markdown report with these sections:\n"
        "1. Taste Profile: concise summary of dominant genres, tones, energy, and patterns.\n"
        "2. Best Tracks Already In The Library: 30 ranked tracks from the provided data. "
        "Include title, artist, why it fits, tone/mood, matching signals, source lists, and URL when present.\n"
        "3. Hidden Gems: 15 tracks from the provided data that look underused, niche, or especially compatible.\n"
        "4. New Discovery Suggestions: 20 tracks that are likely to fit but are not necessarily in the provided data. "
        "Clearly mark them as AI-inferred and not verified against the user's Spotify library.\n"
        "5. Playlist-Specific Recommendations: for the most distinct lists, explain what to play next and why.\n"
        "6. Recommendation Strategy: what to explore next by genre, artist family, tone, and playlist direction.\n\n"
        "Be specific. Prefer track recommendations over generic artist advice. "
        "Avoid recommending the same song twice.\n\n"
        f"Spotify profile JSON:\n{json.dumps(profile, ensure_ascii=False, indent=2)}"
    )


def generate_ai_recommendations(
    playlists: list[dict[str, Any]],
    *,
    api_key: str,
    model: str,
    output_path: str,
    max_tracks: int,
    taste_metadata: dict[str, Any] | None = None,
) -> None:
    from openai import OpenAI

    profile = build_music_profile(
        playlists,
        max_tracks=max_tracks,
        taste_metadata=taste_metadata,
    )
    client = OpenAI(api_key=api_key)
    try:
        response = client.responses.create(
            model=model,
            instructions=(
                "You are a careful music recommendation analyst. You help the user choose "
                "tracks from their own Spotify data and suggest compatible discoveries. "
                "Base conclusions on the supplied metadata. Be honest when something is inferred."
            ),
            input=build_recommendation_prompt(profile),
            max_output_tokens=9000,
        )
    except Exception as error:
        save_ai_error_report(
            output_path,
            error,
            model=model,
            profile=profile,
        )
        return

    recommendation_text = extract_openai_text(response)
    save_ai_recommendation_report(
        output_path,
        recommendation_text,
        model=model,
        profile=profile,
    )


def extract_openai_text(response: Any) -> str:
    if getattr(response, "output_text", None):
        return response.output_text

    output_parts: list[str] = []
    for output_item in getattr(response, "output", []) or []:
        for content_item in getattr(output_item, "content", []) or []:
            text = getattr(content_item, "text", None)
            if text:
                output_parts.append(text)

    if output_parts:
        return "\n".join(output_parts)

    return str(response)


def save_ai_recommendation_report(
    path: str,
    recommendation_text: str,
    *,
    model: str,
    profile: dict[str, Any],
) -> None:
    lines = [
        "# AI Music Recommendations",
        "",
        f"Generated at: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Model: {model}",
        "",
        "## Input Summary",
        "",
        f"- Lists analyzed: {profile['totals']['lists']}",
        f"- Owned playlists: {profile['totals']['owned_playlists']}",
        f"- Library collections: {profile['totals']['library_collections']}",
        f"- Songs/episodes listed: {profile['totals']['listed_items']}",
        f"- Unique tracks sent to AI: {profile['totals']['unique_tracks_in_profile']}",
        "",
        recommendation_text.strip(),
        "",
    ]
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    print(f"Saved AI recommendations to {path}")


def save_ai_error_report(
    path: str,
    error: Exception,
    *,
    model: str,
    profile: dict[str, Any],
) -> None:
    lines = [
        "# AI Music Recommendations",
        "",
        f"Generated at: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Model requested: {model}",
        "",
        "## Status",
        "",
        "The Spotify data export worked, but the OpenAI recommendation call failed.",
        "",
        "## OpenAI Error",
        "",
        str(error),
        "",
        "## Input Summary",
        "",
        f"- Lists analyzed: {profile['totals']['lists']}",
        f"- Owned playlists: {profile['totals']['owned_playlists']}",
        f"- Library collections: {profile['totals']['library_collections']}",
        f"- Songs/episodes listed: {profile['totals']['listed_items']}",
        f"- Unique tracks prepared for AI: {profile['totals']['unique_tracks_in_profile']}",
        "",
        "## Next Step",
        "",
        "Check that the OpenAI API key has active billing/quota, then run the same command again.",
        "",
    ]
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    print(f"Saved AI error report to {path}")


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
    parser.add_argument(
        "--ai-recommendations",
        action="store_true",
        help="Send the fetched music profile to OpenAI and save recommendations.",
    )
    parser.add_argument(
        "--recommendation-output",
        default=DEFAULT_RECOMMENDATION_PATH,
        help="Markdown file path for AI recommendations.",
    )
    parser.add_argument(
        "--openai-model",
        default=None,
        help=f"OpenAI model to use. Defaults to OPENAI_MODEL or {DEFAULT_OPENAI_MODEL}.",
    )
    parser.add_argument(
        "--ai-track-limit",
        type=int,
        default=600,
        help="Maximum ranked unique tracks to send to AI. Use 0 for no limit.",
    )
    args = parser.parse_args()

    openai_config: tuple[str, str] | None = None
    if args.ai_recommendations:
        if not args.my_playlists:
            parser.error("--ai-recommendations requires --my-playlists.")
        if not args.include_tracks:
            parser.error("--ai-recommendations requires --include-tracks.")
        try:
            openai_config = load_openai_config(args.openai_model)
        except RuntimeError as error:
            parser.error(str(error))

    if args.my_playlists:
        spotify = SpotifyClient.from_user_login(
            AI_RECOMMENDATION_SCOPES if args.ai_recommendations else PLAYLIST_SCOPES,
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
            if args.ai_recommendations and openai_config:
                api_key, model = openai_config
                taste_metadata = spotify.get_user_taste_metadata()
                generate_ai_recommendations(
                    playlists,
                    api_key=api_key,
                    model=model,
                    output_path=args.recommendation_output,
                    max_tracks=args.ai_track_limit,
                    taste_metadata=taste_metadata,
                )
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
