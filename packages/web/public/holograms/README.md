# Hologram figures

## head-2.bin

The head every `human` figure is made from. It is Google's
[GNM Head v4](https://github.com/google/GNM) (`v4_0/gnm_head.npz` from `google/gnm-v4` on
Hugging Face), under the Apache License 2.0 in `head.LICENSE.txt`. **It was changed:** 32 of the
253 identity numbers are kept, the 383 expression numbers were combined into 15 face shapes, some
points the app never shows were left out, and all numbers were rounded to 8 or 16 bits. Hair,
and eyebrows are not part of it; `src/lib/hologram/human/hair.ts` makes them. Clothes: below.

Format: a little-endian `uint32` header length, a JSON header with `type`, `at` (offset from the
end of the header) and `n` for each array, then the arrays. The reader is
`src/lib/hologram/human/model.ts`.

## body-2.bin

Clothes, shoes, hands and arms with a skeleton, for every `human` figure. They are made from
Google's GNM Body v4 (`v4_0/gnm_body.npz`, same source and licence as the head). **It was
changed:** the clothes are the model's skin moved outwards and smoothed, the points under them and
the head were left out, a shirt collar, a hood and its cords were added, 52 of the 64 joints and none of the 24 twist helpers are kept, and all
numbers were rounded to 8 or 16 bits. `head-2.bin` fits on its neck exactly, so a face stays the same.

**A change of parts needs a new file name**: a page opened before a release would otherwise read the
new file with the old code.

Format: as `head-2.bin`, with `shift` (from the head's numbers to the body's), `joints` and `parts`
in the header. The reader is `src/lib/hologram/human/skeleton.ts`. There is one
top, with how far along the sleeve each point is; `dress.ts` and `fabric.ts` make a T-shirt, a roll
neck, a shirt or a hoodie of it, and draw folds, seams and buttons. The poses, the walk and the
gestures are our own, in `pose.ts`.

## person.bin

`person.bin` is a bust cut from the sample human `mpfb.glb` of the TalkingHead project,
made with MakeHuman/MPFB and released under CC0. Only the head and shoulders and the face
shapes the app uses were kept.

Format: a little-endian `uint32` header length, a JSON header, then the raw arrays it points
to as `[offset, bytes]` from the end of the header. Positions are `int16` (32767 = 2 units),
normals `int8`, indices `uint16`, face shapes `int8` times their `scale`. The reader is
`src/lib/hologram/person.ts`.
