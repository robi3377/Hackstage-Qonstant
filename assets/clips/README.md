# assets/clips

AI-generated or synthetic concert clips only: no real people, faces, music or
brands. Synthetic clips come from `scripts/make_synthetic_clip.py` (ffmpeg).
Any AI video tool used must be listed in `LIBRARIES.md` and `assets/AI_TOOLS.md`,
and every clip is labeled "AI-generated - Afterglow" visibly and in metadata.

`scripts/ingest_assets.py` turns every video here into a fan clip (vertical 720x1280,
at most 15 s, the label on screen, the audio replaced by a section of a track from
`assets/music/`) and uploads it through the fan API as a simulated fan. Re-running it
skips files already ingested.

## Angles of one moment

Clips that show the same moment from different angles get the same track at the same
offset, so their audio matches and Artist Studio can cut between them. Two ways to say
which clips belong together:

- a shared file-name prefix: `peak_a.mp4`, `peak_b.mp4`, `peak_c.mp4`;
- `moment_groups.json`:

```json
{
  "groups": {
    "pyro_peak": {"energy": "high", "clips": [
      {"file": "a.mp4", "zone": "Front-Left", "crop_x": 0.5},
      {"file": "b.mp4", "zone": "Back-Right"}
    ]}
  },
  "clips": {
    "single.mp4": {"energy": "calm", "zone": "Stands", "crop_x": 0.45}
  }
}
```

- `energy` (calm / medium / high) picks the music section: calm clips get a quiet part,
  high ones a loud part. Without it, it is measured from the clip's motion.
- `zone` is where the simulated fan stands (default: spread over the zones).
- `crop_x` (0-1) is where to cut the vertical frame out of a landscape clip (0.5 = center).
