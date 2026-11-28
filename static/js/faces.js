/* --- Face Blur Picker: scan a timeline's faces, choose who to blur, then run the blur merge --- */
let facePickerState = null; // { mode, timelineId, taskId, scanId, people, selected: Set }

function formatFaceDuration(seconds) {
    const s = Math.round(seconds || 0);
    return s >= 60 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`;
}

function setFacePickerView(view, text = '') {
    document.getElementById('facePickerProgress').style.display = view === 'progress' ? 'block' : 'none';
    document.getElementById('facePickerGrid').style.display = view === 'grid' ? 'grid' : 'none';
    const msg = document.getElementById('facePickerMessage');
    msg.style.display = view === 'message' || view === 'error' ? 'block' : 'none';
    msg.classList.toggle('face-picker-message-error', view === 'error');
    msg.textContent = text;
    document.getElementById('facePickerSelectTools').style.visibility = view === 'grid' ? 'visible' : 'hidden';
}

function updateFacePickerProgress(pct, msg) {
    document.getElementById('facePickerProgressText').textContent = `${msg} (${pct}%)`;
    document.getElementById('facePickerBarFill').style.width = `${pct}%`;
}

function updateFacePickerSelectionUi() {
    if (!facePickerState) return;
    const n = facePickerState.selected.size;
    document.getElementById('facePickerCount').textContent = `${n} selected`;
    document.getElementById('btnFacePickerConfirm').disabled = n === 0 || !facePickerState.scanId;
    document.querySelectorAll('#facePickerGrid .face-card').forEach(card => {
        const id = Number(card.getAttribute('data-person'));
        const checked = facePickerState.selected.has(id);
        card.classList.toggle('selected', checked);
        card.querySelector('input').checked = checked;
    });
}

function toggleFaceSelection(personId, checked) {
    if (!facePickerState) return;
    if (checked) facePickerState.selected.add(personId);
    else facePickerState.selected.delete(personId);
    updateFacePickerSelectionUi();
}

function setAllFaceSelections(checked) {
    if (!facePickerState || !facePickerState.people) return;
    facePickerState.selected = new Set(checked ? facePickerState.people.map(p => p.id) : []);
    updateFacePickerSelectionUi();
}

function renderFacePickerPeople(people, scanId) {
    const grid = document.getElementById('facePickerGrid');
    grid.innerHTML = '';
    if (!people.length) {
        setFacePickerView('message', 'No faces were found in the clips on this timeline.');
        return;
    }
    // A rescan (e.g. after trimming a clip) rewrites <clip>_t<n>.jpg in place, possibly with a
    // different person. Browsers reuse an already-loaded image for the same URL within a page,
    // ignoring no-store, so tie each thumbnail URL to its scan or the card shows the wrong face.
    const version = encodeURIComponent(scanId || Date.now());
    people.forEach(p => {
        const card = document.createElement('label');
        card.className = 'face-card';
        card.setAttribute('data-person', p.id);
        card.innerHTML = `
            <input type="checkbox" class="face-card-check">
            <img src="/faces/${encodeURIComponent(currentSession)}/${encodeURIComponent(p.thumb)}?v=${version}" alt="Person ${p.id}" loading="lazy">
            <div class="face-card-meta">
                <strong>Person ${p.id}</strong>
                <span>${formatFaceDuration(p.seconds)} on screen &bull; ${p.clips.length} clip${p.clips.length === 1 ? '' : 's'}</span>
            </div>`;
        card.querySelector('input').addEventListener('change', e => toggleFaceSelection(p.id, e.target.checked));
        grid.appendChild(card);
    });
    setFacePickerView('grid');
    updateFacePickerSelectionUi();
}

async function openFacePicker(mode, timelineId) {
    if (!currentSession) return;
    const ctx = getTimelineMergeContext(timelineId);
    if (!ctx || ctx.filesInOrder.length < 1) return;
    if (facePickerState) closeFacePicker();

    const state = { mode, timelineId: ctx.timelineId, taskId: null, scanId: null, people: null, selected: new Set() };
    facePickerState = state;

    const info = MERGE_MODE_INFO[mode];
    document.getElementById('facePickerSubtitle').textContent =
        `${ctx.timelineTitle} • ${ctx.filesInOrder.length} clip(s) • ${info.vertical ? 'Merge + Crop + Blur (9:16)' : 'Merge + Blur (original size)'}`;
    document.getElementById('facePickerModal').style.display = 'flex';
    setFacePickerView('progress');
    updateFacePickerProgress(0, 'Starting face scan...');
    updateFacePickerSelectionUi();

    try {
        const res = await fetch('/faces/scan', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ session_id: currentSession, files: ctx.filesInOrder })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Face scan failed');
        state.taskId = data.task_id;

        const result = await pollTask(data.task_id, {
            onProgress: (pct, msg) => { if (facePickerState === state) updateFacePickerProgress(pct, msg); }
        });
        if (facePickerState !== state) return; // closed or replaced meanwhile
        state.taskId = null;
        state.scanId = result.scan_id;
        state.people = result.people || [];
        console.log(`[FaceBlur] Scan ${result.scan_id}: ${state.people.length} people`);
        renderFacePickerPeople(state.people, state.scanId);
    } catch (err) {
        if (facePickerState !== state) return;
        state.taskId = null;
        setFacePickerView('error', err.message);
    }
}

function closeFacePicker() {
    const state = facePickerState;
    facePickerState = null;
    document.getElementById('facePickerModal').style.display = 'none';
    if (state && state.taskId) {
        fetch(`/tasks/${state.taskId}/cancel`, { method: 'POST' })
            .catch(err => console.warn('[FaceBlur] Scan cancel error:', err));
    }
}

function confirmFacePicker() {
    const state = facePickerState;
    if (!state || !state.scanId || state.selected.size === 0) return;
    const selection = { scan_id: state.scanId, people: Array.from(state.selected).sort((a, b) => a - b) };
    closeFacePicker();
    mergeClips(state.mode, state.timelineId, selection);
}

document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && facePickerState) closeFacePicker();
});
