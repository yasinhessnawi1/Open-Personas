# Hologram figures

`person.bin` is a bust cut from the sample human `mpfb.glb` of the TalkingHead project,
made with MakeHuman/MPFB and released under CC0. Only the head and shoulders and the face
shapes the app uses were kept.

Format: a little-endian `uint32` header length, a JSON header, then the raw arrays it points
to as `[offset, bytes]` from the end of the header. Positions are `int16` (32767 = 2 units),
normals `int8`, indices `uint16`, face shapes `int8` times their `scale`. The reader is
`src/lib/hologram/person.ts`.
