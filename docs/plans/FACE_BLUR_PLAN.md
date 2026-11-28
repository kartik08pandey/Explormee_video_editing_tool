# Implementation Plan: Face Detection + Selective Face Blur on Merge

Status: **implemented** 2026-11-28 (`faces.py`, `/faces/scan`, `merge_blur` / `merge_crop_blur`, face picker). Street-shoot footage still untested.

Goal: two new merge buttons, **Merge + Blur** and **Merge + Crop + Blur**, next to *Only Merge* and *Merge + Crop*. They find every distinct face in the timeline's clips and let the user tick one or more of them. They then produce the same output as *Only Merge* / *Merge + Crop*, with those faces smoothly blurred in every frame.

Legend: ❓ = to be confirmed in the spike (Phase 0).

---

## 0. Phase 0 results (2026-11-28, i5-12450H, CPU only)

Setup: OpenCV 5.1.0 (`opencv-python-headless`) + NumPy 2.2 in a throw-away venv. Models from Hugging Face `opencv/face_detection_yunet` (`face_detection_yunet_2023mar.onnx`, 232 KB, **MIT**) and `opencv/face_recognition_sface` (`face_recognition_sface_2021dec.onnx`, 38.7 MB, **Apache-2.0**). Spike scripts: `C:\Users\karti\Desktop\faceblur-spike\scripts\` (`bench_detect.py`, `scan_people.py`, `render_blur.py`).

Test footage: the local session recordings. These are **video-call screen recordings, 1920×1080 at 16 fps**, with the two participants side by side and faces ≈ 150–250 px wide. **No street-shoot sample was available**, so street conditions (small/far faces, passers-by, motion) are **still untested**.

**Detection speed and recall** (60 s = 960 frames, 2 faces in every frame, 4 threads):

| Analysis width | ms/frame (incl. resize) | Frames with both faces @ score ≥ 0.9 | @ score ≥ 0.5 |
| --- | --- | --- | --- |
| 320 | 4.7 | 784 / 960 (82%) | 958 / 960 |
| **640** | **9.1** | 903 / 960 (94%) | **959 / 960** (+1 frame with a 3rd box) |
| 960 | 18.9 | 932 / 960 | 959 / 960 |
| 1280 | 38.7 | 951 / 960 | 956 / 960 |

→ **640 px with the low continuation threshold (0.5)** is the sweet spot for this footage. YuNet's default 0.9 would miss a face in ~6% of frames, so the recall-first thresholds in §3 are necessary, not optional. Street shoots may need 960 px (re-check once a sample exists).

**Tracking + grouping** (`scan_people.py`, 640 px, 8,369 frames from 3 clips across **2 different recordings**):
- 6 tracks grouped into **3 people, all correct**: the host was matched across all 3 clips and both recordings, and the two different guests were kept apart.
- Tracking recall: the host was detected in 8,368 / 8,369 frames; the only gap was 1 frame, which gap-fill covers. Lowest score on a tracked face was 0.68.
- Whole scan (decode + detect + track + SFace) ran at **≈ 4.1× real time** (523 s of video in 127 s).

**Blur render** (`render_blur.py`, 2 clips, 123 s, one person blurred):
- Both modes work: `merge_blur` → 1920×1080, `merge_crop_blur` → 1080×1920, with the blurred person landing correctly in the stacked 9:16 layout. The smooth blur (shrink 12× → Gaussian → upscale, soft elliptical mask, +30% padding) makes the face unrecognisable while keeping the shape of the head and the beard outline.
- **Frame alignment bug found and fixed:** FFmpeg's default rawvideo decode **duplicates the last frame of each clip** (1,649 vs 1,648 frames). That adds 62.5 ms per clip at 16 fps, so video drifts against audio as clips are added. Using **`-fps_mode passthrough` in both the scan and render decoders** gives exact source frame counts (1,968 frames = the plain `/merge` output).
- Speed: blur 5–6 ms/frame. Total render took **35 s (merge_blur) vs 8 s for plain merge**, and **39.5 s (merge_crop_blur) vs 11 s for plain merge+crop**, i.e. **3.6–4.4× slower**. Most of the extra time is piping raw 6 MB BGR frames through Python, not the blur itself. Phase 2 optimisations: pipe `yuv420p` instead of `bgr24` (half the bytes; blur only the Y/U/V ROIs), pass frames with no boxes straight through without copying, and use bigger pipe buffers.

**Extrapolated for a 1-hour session at 16 fps** ❓: scan ≈ 15 min (once, cached) + render ≈ 17–20 min before optimisation. A 10-min street shoot at 30 fps would be roughly 5 + 6 min ❓.

**Things the spike surfaced:**
- The call software's **name labels** ("Nitin Sharma") stay readable after the face is blurred. Hiding those would need a separate "blur a fixed rectangle" option (not in scope; flagged for you).
- OpenCV 5.1 logs a harmless `setPreferableTarget … new graph engine` warning per model load. Silence it in the app, or pin `opencv-python-headless<5` if 4.x proves faster (not measured).

**Spike verdict:** YuNet + SFace are **good enough for the session recordings**: near-100% recall at 640 px and correct person grouping across recordings. The design in §3–4 holds, with the `-fps_mode passthrough` fix. **Open:** run the same scripts on a real street shoot before Phase 2 is signed off.

## 1. Recommendation in one paragraph

Use **OpenCV's YuNet** for face detection and **OpenCV's SFace** for telling faces apart. Both ship inside `opencv-python-headless` as `cv2.FaceDetectorYN` and `cv2.FaceRecognizerSF`, with small ONNX files (YuNet ≈ 230 KB, SFace ≈ 37 MB), so they run on CPU on Windows and macOS with **one new pip dependency**. Faces are linked frame-to-frame into *tracks* (position overlap), and tracks are grouped into *people* (SFace similarity). The user picks people from a thumbnail grid. Blurring happens in Python on raw frames piped between two FFmpeg processes, *before* the existing crop/stack filter, so the current 9:16 layout code is reused unchanged.

## 2. Why YuNet and not MediaPipe

| | **YuNet (OpenCV)** ✅ recommended | MediaPipe Face Detector | SCRFD (InsightFace) | YOLO-face (Ultralytics) |
| --- | --- | --- | --- | --- |
| Size | ≈ 230 KB model | small model, but `mediapipe` wheel is large | 2.5–10 GF models, a few MB | 6–20 MB |
| Input size | **any** (you set it per frame) | **fixed 128×128** (BlazeFace) | any | any |
| Small / distant faces | good (WIDER Face hard AP ≈ 0.71–0.75, depending on version) | weak: the whole frame is shrunk to 128 px; short-range model is for selfies only | best of these (hard AP ≈ 0.78+) | good |
| Extra deps | `opencv-python-headless` only | `mediapipe` (+ its own deps) | `onnxruntime` | `torch`/`ultralytics` |
| Licence | MIT / Apache-2.0 (OpenCV Zoo) | Apache-2.0 | **model weights non-commercial** | **AGPL-3.0** |
| Identity model in same package | yes (SFace) | no | ArcFace (non-commercial weights) | no |

MediaPipe would work for close-up interview framing, but your content includes **street shoots** (people far from camera, passers-by, turned heads), and the merge+crop layout puts **two people side by side in a wide 16:9 frame**, so each face is small relative to the frame. A 128×128 input throws that detail away. YuNet lets us run detection at 960–1280 px wide, where those faces are still detectable. SCRFD is a bit more accurate on tiny faces but its pretrained weights are for non-commercial research use. YOLO is AGPL. Neither is worth that for this tool.

**Upgrade path:** if the spike shows YuNet missing faces in street footage, the detector sits behind one function (`detect(frame) -> boxes`), so it can be swapped for another ONNX detector without touching the rest.

## 3. What "lowest error" means here

For blurring, the costly error is a **missed face for a few frames**: the person is identifiable in that flash. A false blur (blurring a bit of background) is cheap. So the pipeline is tuned for **recall**, and the blur logic is fail-safe:

1. **Detect every frame** (no skipping) at an analysis width of ~1280 px ❓ (tuned in the spike for speed vs. recall).
2. **Low score threshold** (≈ 0.5 instead of YuNet's default 0.9) *for detections that continue an existing selected track*. New, unmatched detections keep a stricter threshold, so noise doesn't create fake people.
3. **Gap filling:** if a selected track disappears for up to ~0.5 s and comes back, interpolate the box across the gap.
4. **Hold:** after a track ends, keep blurring its last box for ~6 frames (covers fast turns and motion blur).
5. **Padding:** blur region = box enlarged ~30% (covers hair, ears, chin), drawn as a soft-edged ellipse.
6. **Strong smooth blur:** Gaussian with kernel ∝ face size (no mosaic, per §9). A light blur can still be recognised, so the strength is tuned in the spike.
7. **Review step:** after the merge, the user previews the result before downloading (the existing merged-preview card). A "frames where a selected face was low-confidence" count is shown, so they know where to look.

## 4. How it fits the existing code

Current flow (`app.py` → `/merge` → `_do_merge`): one FFmpeg command reads `concat_list.txt` and, for `merge_crop`, applies a `filter_complex` (scale to 1920×540, cut halves, stack, pad to 1080×1920). Buttons are generated in `renderTimelineContainerHtml` (`static/js/timeline.js:262-267`) and call `mergeClips(mode, timelineId)` in `static/js/tasks.js`.

New flow for `mode = 'merge_blur'` / `'merge_crop_blur'`:

```
Click "🫥 Merge + Blur" or "🫥 Merge + Crop + Blur"
  │
  ├─► POST /faces/scan {session_id, files}          → 202 {task_id}   (task type 'face_scan')
  │      per clip, skip if cached (faces_<clip>.json, keyed by size + mtime):
  │      ffmpeg decode → raw frames ─► YuNet each frame ─► IoU tracker ─► tracks
  │      SFace embeddings on ~5 best frames per track ─► group tracks into people
  │      save thumbnails  faces/<person>.jpg  + JSON
  │      result: people [{id, thumb_url, seconds_visible, clips}]
  │
  ├─► Modal: thumbnail grid, tick faces (Select all / none), "Blur selected & merge"
  │
  └─► POST /merge {mode:'merge_blur'|'merge_crop_blur', files, blur_people:[ids]} → 202 {task_id}
         ffmpeg #1: -f concat -i list  → rawvideo bgr24 on stdout (source resolution)
         Python : for frame n → which clip / local frame → boxes of selected people → Gaussian blur
         ffmpeg #2: -f rawvideo -i pipe: + -i concat (audio only)
                    → merge_blur: no filter | merge_crop_blur: existing 9:16 filter_complex
                    → libx264 veryfast crf22, AAC 192k
                    → merged_blurred_<ts>.mp4 / merged_cropped_blurred_<ts>.mp4
                      (encode to *_tmp_<hex>.mp4, then os.replace)
```

Notes:
- **Blur before crop.** Detections are in source-pixel coordinates, so blurring the source frames keeps the crop/stack filter unchanged and correct.
- **Frame mapping across clips.** Scan results are stored per clip with frame indices. During the merge, each clip is decoded **separately** with the same flags as the scan (`-fps_mode passthrough`), so frame `i` of clip `k` is exactly the scanned frame `i`. Audio still comes from the concat list. This replaces "ffmpeg #1 reads the concat list" in the diagram above: the concat demuxer is used for audio only. Verified in Phase 0 (§0).
- **Caching.** A face scan of a 10-min clip is the slow part. Caching per clip file means re-merging, reordering clips or changing the selection doesn't rescan. `/trim-clip` and `/split-clip` write new content (new mtime), which invalidates the cache automatically.
- **Identity across clips.** People are grouped across *all* clips in the timeline, so ticking "Person 2" blurs them in every clip. Grouping errors (one person split into two thumbnails) are harmless: the user ticks both. A UI "these are the same person" merge is optional.
- **Cancel and progress.** Both FFmpeg processes are registered via `register_proc` so `/tasks/<id>/cancel` kills them. Progress = frames processed / total frames. `run_ffmpeg_command` assumes one process, so a small `run_ffmpeg_pipeline` helper sits next to it in `app.py`.
- **Task system rules (CLAUDE.md #1–3, #9) are followed:** `secure_filename` on session/file names, `create_task` + 202, atomic tmp-then-replace, same encoding profile.

## 5. Files to change

| File | Change |
| --- | --- |
| `requirements.txt` | `opencv-python-headless>=4.10`, `numpy` |
| `faces.py` (new, next to `app.py`) | detector/recogniser loading, `scan_clip()`, tracker, grouping, `blur_frame()`. Kept out of `app.py`, which is already ~1,400 lines. |
| `app.py` | `POST /faces/scan` + `_do_face_scan`; `GET /faces/<session>/<thumb>`; `merge_blur` and `merge_crop_blur` branches in `/merge` and `_do_merge`; `run_ffmpeg_pipeline` helper. |
| `models/` (git-ignored) | YuNet + SFace ONNX, downloaded on first use from the OpenCV Zoo with SHA-256 check (or vendored: YuNet is 230 KB; SFace's 37 MB is better downloaded). |
| `static/js/timeline.js` | two buttons `btnMergeBlur-<timelineId>` and `btnMergeCropBlur-<timelineId>` (button markup only; card markup unchanged). |
| `static/js/faces.js` (new) | start scan, poll task, render face-picker modal, call `mergeClips(mode, …, selectedIds)` with the blur mode that was clicked. |
| `static/js/tasks.js` | accept both blur modes; disable all four buttons while running; status texts and preview sizing (9:16 only for the crop modes). |
| `templates/components/face_picker.html` (new) + `index.html` include + script tag (`?v=` bump) | modal markup; CSS variables only (CLAUDE.md #7). |
| `static/css/` | face grid styles in a new module imported by `main.css`. |
| `docs/API.md`, `docs/USER_GUIDE.md`, `CHANGELOG.md` | new endpoint, new mode, usage. |

## 6. Phases

| Phase | Work | Gate |
| --- | --- | --- |
| **0. Spike** (½–1 day) | Script outside the app: YuNet on a 10-min street shoot and a session recording at 640 / 960 / 1280 px. Measure ms/frame on the i5-12450H, count missed-face frames by eye on 2–3 hard stretches, check SFace grouping, check concat frame-index alignment. | Pick analysis resolution and thresholds; confirm YuNet is good enough (else swap detector). |
| **1. Backend scan** | `faces.py` + `/faces/scan` task + cache + thumbnails. | Scan JSON + thumbnails for a real timeline; cancel works. |
| **2. Blur merge** | pipeline helper, `merge_blur` and `merge_crop_blur` modes. | Output plays, audio in sync, selected faces blurred, others not, duration equals the matching non-blur mode. |
| **3. UI** | button, picker modal, progress, status texts, dark/light theme. | Full click-through in browser per CONTRIBUTING checklist. |
| **4. Docs** | API, user guide, changelog, known issues (e.g. VFR caveat). | — |

## 7. Performance estimate (to be measured)

Measured in Phase 0 (§0): detection is 9 ms/frame at 640 px; the full scan runs at ≈ 4× real time; the blur render currently takes 3.6–4.4× as long as the matching plain merge. For a 1-hour 16 fps session that is ≈ 15 min scan (once per clip, cached) + ≈ 17–20 min render before the Phase 2 pipe optimisations. Scan and blur can use a reduced thread count so the editor stays responsive.

## 8. Risks

| Risk | Mitigation |
| --- | --- |
| Missed faces (profile, motion blur, far away) | recall-first thresholds, gap fill, hold, padding (§3); detector swappable |
| Same person split into several "people" | harmless (tick all); optional merge in UI |
| Different people grouped as one | conservative grouping threshold; better to over-split |
| VFR footage → frame indices drift between scan and merge | force CFR at the clip's nominal fps in both decodes; spike verifies |
| Clips with different resolutions in one timeline | already a concat constraint today; scan stores per-clip size, blur maps coords per clip |
| Large raw-frame pipes (1080p bgr24 ≈ 6 MB/frame) | stream frame by frame, never buffer the video; pipe-size tuning |

## 9. Decisions (confirmed 2026-11-28)

1. **Selection:** the user picks, per person, whether to blur or not. Only ticked people are blurred; there is no automatic "blur everyone except" mode. Every person found, including brief passers-by, appears in the picker.
2. **Blur style:** **smooth Gaussian blur** (no mosaic). Kernel scales with face size and must be strong enough that the face isn't recognisable (tuned in the spike), applied through a soft-edged elliptical mask.
3. **Modes:** blur is offered both with and without the crop. The timeline gets **four** merge buttons: *Only Merge* (`merge`), *Merge + Crop* (`merge_crop`), *Merge + Blur* (`merge_blur`, original dimensions) and *Merge + Crop + Blur* (`merge_crop_blur`). Both blur modes share the same scan, picker and blur step; they differ only in the encoder's filter (none vs. the existing 9:16 `filter_complex`). Output names: `merged_blurred_<ts>.mp4` and `merged_cropped_blurred_<ts>.mp4`.

## Sources

- YuNet model card (OpenCV Zoo): <https://huggingface.co/opencv/face_detection_yunet>
- OpenCV DNN face detection & recognition tutorial (YuNet + SFace): <https://docs.opencv.org/5.0/tutorials/dnn/dnn_face/dnn_face.html>
- MediaPipe Face Detector guide: <https://developers.google.com/edge/mediapipe/solutions/vision/face_detector/index>
- MediaPipe Face Detector, Python: <https://developers.google.com/edge/mediapipe/solutions/vision/face_detector/python>
