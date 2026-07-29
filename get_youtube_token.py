"""
Run this ONCE on your own computer (not on GitHub) to link your YouTube
channel. It opens a browser window, you log in and approve access, and it
saves token.pickle next to this file.

Requires client_secret.json (downloaded from Google Cloud Console -
APIs & Services -> Credentials -> Create OAuth client ID -> Desktop app)
to be in the same folder as this script.

After running this once, you upload BOTH client_secret.json and
token.pickle as base64 GitHub Secrets (see README.md) and never run
this script again.
"""

import pickle
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    # Needed for the newer features: reading comments (#19), posting a
    # pinned-style top comment (#13), and setting a custom thumbnail (#6).
    "https://www.googleapis.com/auth/youtube.force-ssl",
]
CLIENT_SECRET_FILE = "client_secret.json"
TOKEN_FILE = "token.pickle"

flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET_FILE, SCOPES)
creds = flow.run_local_server(port=0)

with open(TOKEN_FILE, "wb") as f:
    pickle.dump(creds, f)

print(f"\nDone! {TOKEN_FILE} was created. Now run these two commands and")
print("copy their output into GitHub Secrets as instructed in README.md:\n")
print(f"  base64 -w 0 {CLIENT_SECRET_FILE}   ->  YOUTUBE_CLIENT_SECRET_B64")
print(f"  base64 -w 0 {TOKEN_FILE}           ->  YOUTUBE_TOKEN_B64")
