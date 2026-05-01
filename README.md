# Spotify API Python Starter

This project contains a small Python client for Spotify's Web API.

It supports two modes:

- Public catalog calls using the client-credentials flow.
- User-owned playlist and Liked Songs calls using Spotify login in your browser.
- AI music recommendations using OpenAI and your Spotify metadata.

## Setup

1. Create an app in the Spotify Developer Dashboard.
2. Copy `.env.example` to `.env`.
3. Put your credentials in `.env`.
4. In your Spotify app settings, add this Redirect URI exactly:

```text
http://127.0.0.1:3000
```

5. Install dependencies:

```powershell
pip install -r requirements.txt
```

Your `.env` file should look like this:

```text
SPOTIFY_CLIENT_ID=your_client_id_here
SPOTIFY_CLIENT_SECRET=your_client_secret_here
SPOTIFY_REDIRECT_URI=http://127.0.0.1:3000
OPENAI_API_KEY=your_openai_api_key_here
OPENAI_MODEL=gpt-5.4-mini
```

`SPOTIFY_REDIRECT_URI` is optional if you use the default above.
`OPENAI_MODEL` is optional; the app defaults to `gpt-5.4-mini`.

## Run

Search for tracks:

```powershell
python spotify_api.py "Daft Punk" --type track --limit 5 --market ES
```

Search for artists:

```powershell
python spotify_api.py "Rosalia" --type artist --limit 3
```

Get playlists owned by your Spotify account:

```powershell
python spotify_api.py --my-playlists
```

Get playlists owned by your Spotify account, your Liked Songs, and the songs inside them:

```powershell
python spotify_api.py --my-playlists --include-tracks
```

This also creates a readable report file named `playlist_report.txt`. The report
contains:

- How many owned playlists were found.
- Whether the `Liked Songs` library collection was included.
- Every owned playlist found.
- How many tracks were listed for each owned playlist.
- Which owned playlists were not accessible.
- Every song listed under each accessible owned playlist and `Liked Songs`.

Skip `Liked Songs` if you only want normal playlists:

```powershell
python spotify_api.py --my-playlists --include-tracks --skip-liked-songs
```

Save all owned playlist, Liked Songs, and song data to JSON:

```powershell
python spotify_api.py --my-playlists --include-tracks --output my_playlists.json
```

Choose a different report file name:

```powershell
python spotify_api.py --my-playlists --include-tracks --report-output spotify_report.txt
```

Print every song in the terminal:

```powershell
python spotify_api.py --my-playlists --include-tracks --tracks-preview -1
```

Generate AI recommendations from owned playlists and Liked Songs:

```powershell
python spotify_api.py --my-playlists --include-tracks --tracks-preview 0 --ai-recommendations
```

This creates `ai_recommendations.md`. The AI input includes:

- owned playlists
- Liked Songs
- songs inside each list
- playlist names and source lists
- artists, albums, popularity, explicit flag, and Spotify URLs
- Spotify top-artist genre data when available
- inferred tone and mood from the available metadata

Choose a different AI recommendation file:

```powershell
python spotify_api.py --my-playlists --include-tracks --ai-recommendations --recommendation-output my_ai_recs.md
```

The first playlist run opens Spotify login in your browser. After login, the app
saves a local `.spotify_token.json` file so you do not need to log in every time.

## Use In Your Own Code

```python
from spotify_api import SpotifyClient

spotify = SpotifyClient.from_env()
results = spotify.search("Bad Bunny", search_type="track", limit=5, market="ES")
track = spotify.get_track(results["tracks"]["items"][0]["id"], market="ES")

print(track["name"])
```

Get owned playlists in your own code:

```python
from spotify_api import PLAYLIST_SCOPES, SpotifyClient

spotify = SpotifyClient.from_user_login(PLAYLIST_SCOPES)
playlists = spotify.get_owned_current_user_playlists_with_tracks()

for playlist in playlists:
    print(playlist["name"])
    for item in playlist["items"]:
        print("  ", item["name"])
```
