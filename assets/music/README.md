# assets/music

AI-generated tracks for the fictional setlist only (Neon Ferry, Glass Tide,
Paper Comets, Low Orbit Love, Afterglow). No real or third-party music.
Record the tool used for each track in `LIBRARIES.md` and `assets/AI_TOOLS.md`.

`scripts/ingest_assets.py` uses sections of these tracks as the audio of the ingested
clips (the label "AI-generated - Afterglow" goes into each clip's metadata). Each track
is matched to a setlist song:

1. by `tracks.json` if present: `{"My Track.mp3": "Paper Comets"}`;
2. else by exact title (`Afterglow.mp3` -> Afterglow);
3. else by the first word (`Neon Tide.mp3` -> Neon Ferry, `Glass Hours.mp3` -> Glass Tide);
4. else the next song that has no track yet.

A track plays from its song's start, so a section at offset 72 s of the Afterglow track
means the clip was filmed 72 s into Afterglow. Formats: mp3, wav, m4a, aac, ogg, flac.
