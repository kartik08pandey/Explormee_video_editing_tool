"""
Face detection, grouping and blurring for the Merge + Blur modes.

Pipeline (see docs/plans/FACE_BLUR_PLAN.md):
  scan:   FFmpeg decode -> YuNet detection per frame -> IoU tracker -> SFace embeddings
          per track -> tracks grouped into people across all clips of a timeline.
  render: FFmpeg decode per clip -> Gaussian-blur the selected people's boxes in Python
          -> FFmpeg encode (optionally through the 9:16 merge+crop filter).

OpenCV and NumPy are imported lazily so the rest of the editor runs without them.
"""
import hashlib
import json
import os
import subprocess
import threading
import time
import urllib.request
import uuid

APP_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(APP_DIR, 'models')
MODEL_FILES = {
    'yunet': (
        'face_detection_yunet_2023mar.onnx',
        'https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx',
        '8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4',
    ),
    'sface': (
        'face_recognition_sface_2021dec.onnx',
        'https://huggingface.co/opencv/face_recognition_sface/resolve/main/face_recognition_sface_2021dec.onnx',
        '0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79',
    ),
}

SCAN_VERSION = 1           # bump when scan output changes, to invalidate cached scans
ANALYSIS_WIDTH = 640       # detector input width (Phase 0: best speed/recall trade-off)
CONTINUE_SCORE = 0.5       # min score to extend an existing track (recall first)
NEW_TRACK_SCORE = 0.8      # min score to start a new track (keeps noise out)
IOU_MATCH = 0.3            # min box overlap to link a detection to a track
TRACK_HOLD_FRAMES = 8      # frames a track may go undetected and still be extended
MIN_TRACK_FRAMES = 3       # shorter tracks are treated as noise
SAME_PERSON = 0.363        # SFace cosine threshold (OpenCV recommendation)
EMBED_SAMPLES = 5          # best-scoring frames per track used for its embedding

# Blur shape: a large oval over the whole head (hair, forehead, chin), not just the face box.
BLUR_SCALE_X = 1.55        # oval width  = face box width  x this
BLUR_SCALE_Y = 1.40        # oval height = face box height x this
BLUR_SHIFT_Y = -0.08       # move the oval up by this fraction of the box height (covers hair)
BLUR_CELLS = 10            # the oval is blurred down to ~this many cells across: no features survive
BLUR_EDGE = 0.015          # edge feather as a fraction of the oval width (small = crisp oval edge)
GAP_FILL_FRAMES = 8        # interpolate a box across missed frames up to this gap
BLUR_HOLD_FRAMES = 6       # keep blurring the last box this long after a track ends


class ProcGroup:
    """Several subprocesses that must be killed together when a task is cancelled."""

    def __init__(self):
        self.procs = []
        self.killed = False

    def add(self, proc):
        self.procs.append(proc)
        if self.killed:
            self.kill()
        return proc

    def kill(self):
        self.killed = True
        for p in self.procs:
            try:
                p.kill()
            except Exception:
                pass


class _StderrTail:
    """Drain a process's stderr in the background, keeping the last lines for error messages."""

    def __init__(self, proc):
        self.lines = []
        self.thread = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        self.thread.start()

    def _drain(self, proc):
        try:
            for line in proc.stderr:
                self.lines.append(line.decode('utf-8', 'replace') if isinstance(line, bytes) else line)
                if len(self.lines) > 40:
                    self.lines.pop(0)
        except Exception:
            pass

    def text(self):
        self.thread.join(timeout=1.0)
        return ''.join(self.lines[-15:]).strip() or 'Unknown FFmpeg error'


def _cv():
    """Import OpenCV + NumPy, with an actionable error if they are missing."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        raise RuntimeError("Face blur needs OpenCV. Install it with: pip install -r requirements.txt")
    try:  # silence "new graph engine" warnings from OpenCV 5
        cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
    except Exception:
        pass
    return cv2, np


def ensure_models(set_progress=None):
    """Download the YuNet and SFace ONNX models into models/ on first use (SHA-256 checked)."""
    os.makedirs(MODELS_DIR, exist_ok=True)
    paths = {}
    for key, (name, url, sha256) in MODEL_FILES.items():
        path = os.path.join(MODELS_DIR, name)
        if not os.path.isfile(path):
            if set_progress:
                set_progress(1, f"Downloading face model {name} (first use only)...")
            tmp = f"{path}.tmp_{uuid.uuid4().hex[:8]}"
            try:
                urllib.request.urlretrieve(url, tmp)
                with open(tmp, 'rb') as f:
                    digest = hashlib.sha256(f.read()).hexdigest()
                if digest != sha256:
                    raise RuntimeError(f"Checksum mismatch for {name}")
                os.replace(tmp, path)
            except Exception as e:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise RuntimeError(f"Could not download face model {name}: {e}")
        paths[key] = path
    return paths


def probe_video(path):
    """Return decoded frame size (rotation applied), frame rate string and duration of a clip."""
    cmd = ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-select_streams', 'v:0',
           '-show_streams', '-show_format', path]
    data = json.loads(subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, check=True).stdout)
    stream = (data.get('streams') or [None])[0]
    if not stream:
        raise RuntimeError(f"No video stream in {os.path.basename(path)}")
    w, h = int(stream['width']), int(stream['height'])
    rotation = 0
    for sd in stream.get('side_data_list', []):
        if 'rotation' in sd:
            rotation = int(float(sd['rotation']))
    rotation = rotation or int(float(stream.get('tags', {}).get('rotate', 0)))
    if abs(rotation) % 180 == 90:
        w, h = h, w
    fps = stream.get('avg_frame_rate') or stream.get('r_frame_rate') or '30/1'
    if fps.startswith('0/') or fps.endswith('/0'):
        fps = stream.get('r_frame_rate') or '30/1'
    num, den = (int(x) for x in fps.split('/'))
    duration = float(data.get('format', {}).get('duration') or stream.get('duration') or 0)
    return {'width': w, 'height': h, 'fps': fps, 'fps_value': num / den if den else 30.0, 'duration': duration}


def _open_decoder(path, width, height, group):
    """Decode a clip to raw BGR frames at an exact size, one output frame per source frame."""
    cmd = ['ffmpeg', '-nostdin', '-v', 'error', '-i', path,
           '-vf', f'scale={width}:{height}', '-fps_mode', 'passthrough',
           '-f', 'rawvideo', '-pix_fmt', 'bgr24', 'pipe:1']
    proc = group.add(subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      bufsize=width * height * 3 * 2))
    return proc, _StderrTail(proc)


def _iou(a, b):
    ax2, ay2, bx2, by2 = a[0] + a[2], a[1] + a[3], b[0] + b[2], b[1] + b[3]
    iw = max(0.0, min(ax2, bx2) - max(a[0], b[0]))
    ih = max(0.0, min(ay2, by2) - max(a[1], b[1]))
    inter = iw * ih
    return inter / (a[2] * a[3] + b[2] * b[3] - inter + 1e-9)


# --- Scanning -------------------------------------------------------------------------

def _cache_paths(faces_dir, clip_name):
    stem = os.path.splitext(clip_name)[0]
    return os.path.join(faces_dir, f"{stem}.faces.json"), stem


def _cache_key(clip_path):
    st = os.stat(clip_path)
    return {'size': st.st_size, 'mtime': int(st.st_mtime), 'version': SCAN_VERSION}


def _scan_clip(clip_path, clip_name, faces_dir, models, group, on_frame):
    """Detect and track faces in one clip; returns a JSON-able dict (also written to the cache)."""
    cv2, np = _cv()
    cache_path, stem = _cache_paths(faces_dir, clip_name)
    info = probe_video(clip_path)
    W, H = info['width'], info['height']
    aw = min(ANALYSIS_WIDTH, W)
    ah = max(2, round(H * aw / W))
    scale = W / aw
    detector = cv2.FaceDetectorYN.create(models['yunet'], '', (aw, ah), score_threshold=CONTINUE_SCORE,
                                         nms_threshold=0.3, top_k=50)
    recognizer = cv2.FaceRecognizerSF.create(models['sface'], '')

    proc, err = _open_decoder(clip_path, W, H, group)
    frame_bytes = W * H * 3
    tracks, active, fi = [], [], 0
    while True:
        buf = proc.stdout.read(frame_bytes)
        if len(buf) < frame_bytes:
            break
        frame = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
        _, faces = detector.detect(cv2.resize(frame, (aw, ah), interpolation=cv2.INTER_AREA))
        faces = [] if faces is None else faces.copy()
        for f in faces:
            f[:14] *= scale  # box + 5 landmarks back to full resolution
        used = set()
        for tr in active:
            best, bj = IOU_MATCH, None
            for j, f in enumerate(faces):
                if j not in used:
                    ov = _iou(tr['last'], f[:4])
                    if ov > best:
                        best, bj = ov, j
            if bj is not None:
                used.add(bj)
                _extend_track(tr, faces[bj], fi, frame, recognizer)
        for j, f in enumerate(faces):
            if j not in used and f[14] >= NEW_TRACK_SCORE:
                tr = {'dets': [], 'samples': [], 'best': (-1.0, None)}
                _extend_track(tr, f, fi, frame, recognizer)
                active.append(tr)
                tracks.append(tr)
        active = [t for t in active if fi - t['dets'][-1][0] <= TRACK_HOLD_FRAMES]
        fi += 1
        on_frame()
    proc.wait()
    if group.killed:
        raise RuntimeError('Cancelled')
    if proc.returncode not in (0, None) and fi == 0:
        raise RuntimeError(f"Could not decode {clip_name}: {err.text()}")

    out_tracks = []
    for tr in tracks:
        if len(tr['dets']) < MIN_TRACK_FRAMES:
            continue
        embs = [recognizer.feature(s[1]).flatten() for s in tr['samples']]
        emb = np.mean([e / (np.linalg.norm(e) + 1e-9) for e in embs], axis=0)
        emb = emb / (np.linalg.norm(emb) + 1e-9)
        tid = len(out_tracks)
        thumb_name = f"{stem}_t{tid}.jpg"
        thumb = tr['best'][1]
        th, tw = thumb.shape[:2]
        if th > 0 and tw > 0:
            thumb = cv2.resize(thumb, (max(1, round(tw * 160 / th)), 160), interpolation=cv2.INTER_AREA)
            cv2.imwrite(os.path.join(faces_dir, thumb_name), thumb, [cv2.IMWRITE_JPEG_QUALITY, 88])
        out_tracks.append({
            'id': tid,
            'dets': [[d[0], round(d[1], 1), round(d[2], 1), round(d[3], 1), round(d[4], 1)] for d in tr['dets']],
            'score': round(tr['best'][0], 3),
            'emb': [round(float(v), 5) for v in emb],
            'thumb': thumb_name,
        })

    result = {'key': _cache_key(clip_path), 'width': W, 'height': H, 'frames': fi, 'fps': info['fps'],
              'tracks': out_tracks}
    tmp = f"{cache_path}.tmp_{uuid.uuid4().hex[:8]}"
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(result, f)
    os.replace(tmp, cache_path)
    return result


def _extend_track(tr, f, fi, frame, recognizer):
    """Append a detection to a track, keeping its best thumbnail and top embedding samples."""
    score = float(f[14])
    x, y, w, h = (float(v) for v in f[:4])
    tr['dets'].append((fi, x, y, w, h))
    tr['last'] = f[:4].copy()
    if len(tr['samples']) < EMBED_SAMPLES or score > tr['samples'][-1][0]:
        crop = recognizer.alignCrop(frame, f)
        tr['samples'] = sorted(tr['samples'] + [(score, crop)], key=lambda s: -s[0])[:EMBED_SAMPLES]
    if score > tr['best'][0]:
        H, W = frame.shape[:2]
        x0, y0 = max(0, int(x - w * 0.25)), max(0, int(y - h * 0.25))
        x1, y1 = min(W, int(x + w * 1.25)), min(H, int(y + h * 1.25))
        if x1 > x0 and y1 > y0:
            tr['best'] = (score, frame[y0:y1, x0:x1].copy())


def _load_cached_scan(clip_path, clip_name, faces_dir):
    cache_path, _ = _cache_paths(faces_dir, clip_name)
    if not os.path.isfile(cache_path):
        return None
    try:
        with open(cache_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if data.get('key') == _cache_key(clip_path) else None
    except Exception:
        return None


def _group_people(clip_scans):
    """Greedily group tracks from all clips into people by SFace embedding similarity."""
    _, np = _cv()
    items = []
    for clip_name, scan in clip_scans:
        for t in scan['tracks']:
            items.append({'clip': clip_name, 'track': t['id'], 'frames': len(t['dets']), 'score': t['score'],
                          'thumb': t['thumb'], 'emb': np.asarray(t['emb'], dtype=np.float32)})
    people = []
    for it in sorted(items, key=lambda i: -i['frames']):
        best, target = SAME_PERSON, None
        for p in people:
            sim = max(float(it['emb'] @ m['emb']) for m in p)
            if sim > best:
                best, target = sim, p
        if target is not None:
            target.append(it)
        else:
            people.append([it])
    people.sort(key=lambda p: -sum(m['frames'] for m in p))
    return people


def scan_timeline(session_dir, clip_names, set_progress=None, register_proc=None):
    """Scan every clip of a timeline (using cached scans when the clip is unchanged) and group people.

    Writes faces/scan_<id>.json and returns {'scan_id', 'people': [...]}.
    """
    _cv()
    faces_dir = os.path.join(session_dir, 'faces')
    os.makedirs(faces_dir, exist_ok=True)
    group = ProcGroup()
    if register_proc:
        register_proc(group)
    models = ensure_models(set_progress)

    infos, total_frames = [], 0
    for name in clip_names:
        path = os.path.join(session_dir, name)
        cached = _load_cached_scan(path, name, faces_dir)
        if cached:
            est = cached['frames']
        else:
            info = probe_video(path)
            est = max(1, int(info['duration'] * info['fps_value']))
        infos.append((name, path, cached, est))
        if not cached:
            total_frames += est

    done = [0]
    last_report = [0.0]
    t_start = time.time()

    def on_frame():
        done[0] += 1
        now = time.time()
        if set_progress and now - last_report[0] > 0.5:
            last_report[0] = now
            pct = 2 + 95 * done[0] / max(total_frames, 1)
            rate = done[0] / max(now - t_start, 1e-6)
            eta = (total_frames - done[0]) / max(rate, 1e-6)
            set_progress(min(97, pct), f"Scanning faces... about {int(eta // 60)}m {int(eta % 60)}s left")

    clip_scans = []
    for name, path, cached, _ in infos:
        if group.killed:
            raise RuntimeError('Cancelled')
        scan = cached or _scan_clip(path, name, faces_dir, models, group, on_frame)
        clip_scans.append((name, scan))

    if set_progress:
        set_progress(98, "Grouping faces into people...")
    people = _group_people(clip_scans)
    fps_by_clip = {name: _fps_value(scan['fps']) for name, scan in clip_scans}

    scan_id = uuid.uuid4().hex[:12]
    summary = []
    for i, members in enumerate(people):
        best = max(members, key=lambda m: m['score'])
        seconds = sum(m['frames'] / fps_by_clip[m['clip']] for m in members)
        summary.append({
            'id': i + 1,
            'thumb': best['thumb'],
            'seconds': round(seconds, 1),
            'clips': sorted({m['clip'] for m in members}, key=clip_names.index),
            'tracks': [[m['clip'], m['track']] for m in members],
        })
    with open(os.path.join(faces_dir, f"scan_{scan_id}.json"), 'w', encoding='utf-8') as f:
        json.dump({'clips': clip_names, 'people': summary}, f)
    return {'scan_id': scan_id, 'people': [{k: v for k, v in p.items() if k != 'tracks'} for p in summary],
            'clip_count': len(clip_names)}


def _fps_value(fps):
    num, den = (int(x) for x in str(fps).split('/'))
    return num / den if den else 30.0


def load_scan(session_dir, scan_id):
    path = os.path.join(session_dir, 'faces', f"scan_{scan_id}.json")
    if not os.path.isfile(path):
        return None
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


# --- Rendering ------------------------------------------------------------------------

def _boxes_for_clip(scan, track_ids, sx, sy):
    """Map frame index -> list of boxes (in output pixels) for the selected tracks of one clip."""
    boxes = {}
    for t in scan['tracks']:
        if t['id'] not in track_ids:
            continue
        dets = [(d[0], [d[1] * sx, d[2] * sy, d[3] * sx, d[4] * sy]) for d in t['dets']]
        for (fa, ba), (fb, bb) in zip(dets, dets[1:]):
            end = fb if fb - fa <= GAP_FILL_FRAMES + 1 else fa + 1
            for f in range(fa, end):
                k = (f - fa) / (fb - fa)
                boxes.setdefault(f, []).append([a + (b - a) * k for a, b in zip(ba, bb)])
        lf, lb = dets[-1]
        for f in range(lf, lf + BLUR_HOLD_FRAMES + 1):
            boxes.setdefault(f, []).append(lb)
    return boxes


def _blur_box(cv2, np, frame, x, y, w, h):
    """Cover a face with a large, heavily blurred oval (head-sized, crisp edge, no visible features)."""
    H, W = frame.shape[:2]
    rw, rh = w * BLUR_SCALE_X / 2, h * BLUR_SCALE_Y / 2
    cx, cy = x + w / 2, y + h / 2 + h * BLUR_SHIFT_Y
    edge = max(1.5, 2 * rw * BLUR_EDGE)
    pad = int(edge * 3) + 1  # room for the feather outside the oval
    x0, y0 = max(0, int(cx - rw) - pad), max(0, int(cy - rh) - pad)
    x1, y1 = min(W, int(cx + rw) + pad), min(H, int(cy + rh) + pad)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return
    roi = frame[y0:y1, x0:x1]
    rw_px, rh_px = x1 - x0, y1 - y0
    oval = np.zeros((rh_px, rw_px), np.float32)
    cv2.ellipse(oval, ((cx - x0, cy - y0), (2 * rw, 2 * rh), 0), 1.0, -1, cv2.LINE_AA)
    # Shrink to a few cells and soften, averaging only pixels inside the oval (normalised blur),
    # so the wall behind does not bleed in: a smooth wash of the head's own colours.
    # The averaging runs on a ~4x-cells preview so the per-frame cost stays small.
    cells_h = max(2, round(BLUR_CELLS * rh_px / rw_px))
    mid = (BLUR_CELLS * 4, cells_h * 4)
    mid_roi = cv2.resize(roi, mid, interpolation=cv2.INTER_AREA).astype(np.float32)
    mid_oval = cv2.resize(oval, mid, interpolation=cv2.INTER_AREA)
    num = cv2.resize(mid_roi * mid_oval[..., None], (BLUR_CELLS, cells_h), interpolation=cv2.INTER_AREA)
    den = cv2.resize(mid_oval, (BLUR_CELLS, cells_h), interpolation=cv2.INTER_AREA)
    num, den = cv2.GaussianBlur(num, (0, 0), 1.0), cv2.GaussianBlur(den, (0, 0), 1.0)
    small = np.clip(num / np.maximum(den, 1e-3)[..., None], 0, 255).astype(np.uint8)
    blurred = cv2.resize(small, (rw_px, rh_px), interpolation=cv2.INTER_CUBIC)
    mask = cv2.GaussianBlur(oval, (0, 0), edge)
    roi[:] = cv2.blendLinear(blurred, roi, mask, 1.0 - mask)




def render_blurred_merge(session_dir, clip_names, scan_id, person_ids, concat_list_path, out_path,
                         video_filter=None, set_progress=None, register_proc=None):
    """Merge clips with the selected people blurred; video_filter is an optional filter_complex
    that reads [0:v] and writes [outv] (the 9:16 merge+crop layout)."""
    cv2, np = _cv()
    group = ProcGroup()
    if register_proc:
        register_proc(group)

    scan_meta = load_scan(session_dir, scan_id)
    if not scan_meta:
        raise RuntimeError('Face scan not found. Please scan the timeline again.')
    faces_dir = os.path.join(session_dir, 'faces')
    selected = {}  # clip name -> set of track ids
    for p in scan_meta['people']:
        if p['id'] in person_ids:
            for clip, tid in p['tracks']:
                selected.setdefault(clip, set()).add(tid)

    clips = []
    for name in clip_names:
        path = os.path.join(session_dir, name)
        scan = _load_cached_scan(path, name, faces_dir) if name in selected else None
        if name in selected and not scan:
            raise RuntimeError(f"{name} changed since the face scan. Please scan the timeline again.")
        clips.append((name, path, scan, probe_video(path)))

    W, H = clips[0][3]['width'], clips[0][3]['height']
    W, H = W - W % 2, H - H % 2  # yuv420p needs even dimensions
    total_frames = sum(max(1, int(c[3]['duration'] * c[3]['fps_value'])) for c in clips)

    tmp_path = f"{os.path.splitext(out_path)[0]}_tmp_{uuid.uuid4().hex[:8]}.mp4"
    enc_cmd = ['ffmpeg', '-y', '-nostdin', '-v', 'error',
               '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', f'{W}x{H}', '-r', clips[0][3]['fps'], '-i', 'pipe:0',
               '-f', 'concat', '-safe', '0', '-i', concat_list_path]
    enc_cmd += ['-filter_complex', video_filter, '-map', '[outv]'] if video_filter else ['-map', '0:v']
    enc_cmd += ['-map', '1:a?', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '22',
                '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k', tmp_path]
    encoder = group.add(subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, bufsize=W * H * 3 * 2))
    enc_err = _StderrTail(encoder)

    try:
        try:
            _write_blurred_frames(cv2, np, clips, selected, W, H, encoder, group, set_progress, total_frames)
            encoder.stdin.close()
        except OSError:  # broken pipe: the encoder died or the task was cancelled
            if not group.killed:
                encoder.wait()
                raise RuntimeError(f"Encoder stopped: {enc_err.text()}")
        encoder.wait()
        if group.killed:
            raise RuntimeError('Cancelled')
        if encoder.returncode != 0:
            raise RuntimeError(f"Encoder failed (code {encoder.returncode}): {enc_err.text()}")
        os.replace(tmp_path, out_path)
    finally:
        if encoder.poll() is None:
            group.kill()
        if os.path.exists(tmp_path):
            try:
                encoder.wait(timeout=5)
                os.remove(tmp_path)
            except Exception:
                pass


def _write_blurred_frames(cv2, np, clips, selected, W, H, encoder, group, set_progress, total_frames):
    """Decode each clip, blur the selected people's boxes and stream the frames into the encoder."""
    frame_bytes = W * H * 3
    written, last_report, t_start = 0, 0.0, time.time()
    for name, path, scan, _ in clips:
        boxes = _boxes_for_clip(scan, selected[name], W / scan['width'], H / scan['height']) if scan else {}
        dec, dec_err = _open_decoder(path, W, H, group)
        fi = 0
        while True:
            buf = dec.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            if fi in boxes:
                frame = np.frombuffer(buf, np.uint8).reshape(H, W, 3).copy()
                for b in boxes[fi]:
                    _blur_box(cv2, np, frame, *b)
                buf = frame.tobytes()
            encoder.stdin.write(buf)
            fi += 1
            written += 1
            now = time.time()
            if set_progress and now - last_report > 0.5:
                last_report = now
                rate = written / max(now - t_start, 1e-6)
                eta = max(0, total_frames - written) / max(rate, 1e-6)
                set_progress(min(98, 2 + 96 * written / max(total_frames, written)),
                             f"Blurring faces & encoding... about {int(eta // 60)}m {int(eta % 60)}s left")
        dec.wait()
        if group.killed:
            raise RuntimeError('Cancelled')
        if fi == 0:
            raise RuntimeError(f"Could not decode {name}: {dec_err.text()}")
