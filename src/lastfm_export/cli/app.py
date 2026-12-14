import typer

from lastfm_export.cli.commands_artists import (
    enrich_albums_cmd,
    enrich_artists_cmd,
    enrich_tracks_cmd,
)
from lastfm_export.cli.commands_enrich import enrich_app
from lastfm_export.cli.commands_personal import (
    loved_tracks_app,
    profile_app,
    top_artists_app,
    top_tracks_app,
    top_albums_app,
)
from lastfm_export.cli.commands_scrobbles import scrobbles_app


def _try_load_dotenv() -> None:
    # Optional dependency: available only if installed via `lastfm-export[dotenv]`
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


_try_load_dotenv()

app = typer.Typer(no_args_is_help=True)
app.add_typer(scrobbles_app, name="scrobbles")
app.add_typer(loved_tracks_app, name="loved-tracks")
app.add_typer(profile_app, name="profile")
app.add_typer(top_artists_app, name="top-artists")
app.add_typer(top_tracks_app, name="top-tracks")
app.add_typer(top_albums_app, name="top-albums")
app.add_typer(enrich_app, name="enrich")
enrich_app.command("artists")(enrich_artists_cmd)
enrich_app.command("tracks")(enrich_tracks_cmd)
enrich_app.command("albums")(enrich_albums_cmd)


def main() -> None:
    app()
