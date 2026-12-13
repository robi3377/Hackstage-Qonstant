# assets/subtitles

One `.srt` file per setlist song. The lyrics are invented for this demo (written with Claude Code) and belong to no real
song. Times count from the start of the song, in step with the song sections in `backend/app/config.py`: verses, choruses
and the bridge have lines, the intro and the outro have none.

Artist Studio burns the lines that fall inside an edit into the video when "Burn in subtitles" is on
(`backend/app/subtitles.py`). The AI-generated tracks in `assets/music` were made separately: if one of them has vocals,
it does not sing these words.
