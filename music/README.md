# Music bed for recap.py

Put royalty-free / licensed tracks here (.mp3 .m4a .wav .ogg .flac .opus).

- `--music auto` (default): a track is always added when this folder has tracks — loud (-25 LUFS) when the
  video's own background is weak, subtle (-32 LUFS) under the original score otherwise.
- `--music always`: always add a track.
- `--music none`: never add one.
- `--music path/to/song.mp3`: use that file.

The track is picked per video, looped, faded in/out and ducked under the narration.
