/** Show the current upload and follow its curation marker, not a global Glue run. */
import { api } from './api.js';

const stages = ['upload', 'validation', 'curation'];
const notes = {
  pending: 'Pending', active: 'In progress', done: 'Done',
  paused: 'Not confirmed', failed: 'Needs attention', skipped: 'Skipped',
};
const outcomes = {
  READY: ['done', 'This batch is ready to query in Athena.'],
  EMPTY: ['skipped', 'No rows were eligible for curation. Your CSV outputs are still available.'],
  QUARANTINED: ['failed', 'This batch exceeded the transform’s invalid-row limit. Check the pipeline for job details.'],
  NOT_CONFIGURED: ['skipped', 'Glue curation is not configured in this environment.'],
};

export function initTimeline() {
  const timeline = document.querySelector('#timeline');
  const panel = document.querySelector('#curation-panel');
  const message = document.querySelector('#curation-message');
  const link = document.querySelector('#curation-link');
  let timer;
  let generation = 0;

  function setStage(stage, state) {
    const step = timeline.querySelector(`[data-stage="${stage}"]`);
    step.className = `timeline-step is-${state}`;
    step.querySelector('.timeline-note').textContent = notes[state];
    if (state === 'active') step.setAttribute('aria-current', 'step');
    else step.removeAttribute('aria-current');
  }

  function stop() {
    clearTimeout(timer);
    return ++generation;
  }

  function curation(state, text) {
    setStage('curation', state);
    message.textContent = text;
    panel.dataset.state = state;
    const ready = state === 'done';
    link.href = ready ? '#/analytics' : '#/pipeline';
    link.textContent = ready ? 'Open analytics →' : 'View pipeline →';
  }

  window.addEventListener('streamforge:status', ({ detail: { stage, state } }) => {
    if (!stage) return;
    timeline.hidden = false;
    if (stage === 'upload' && state === 'processing') {
      stop();
      panel.hidden = true;
      for (const name of stages) setStage(name, 'pending');
    }
    if (stage === 'validation') setStage('upload', 'done');
    setStage(stage, { processing: 'active', complete: 'done', paused: 'paused', error: 'failed' }[state]);
  });

  window.addEventListener('streamforge:result', ({ detail }) => {
    const current = stop();
    const deadline = Date.now() + 8 * 60_000;
    panel.hidden = false;
    curation('active', 'Waiting for this batch’s curated Parquet output.');

    async function check() {
      try {
        const data = await api(`/status?key=${encodeURIComponent(detail.key)}&stage=curation`);
        if (current !== generation) return;
        if (Object.hasOwn(outcomes, data.curation)) {
          curation(...outcomes[data.curation]);
          return;
        }
        if (data.curation === 'WAITING' && Date.now() < deadline) {
          timer = setTimeout(check, 15_000);
          return;
        }
        curation('paused', 'Curated output is not confirmed yet. Your CSVs are ready; check Pipeline for job activity.');
      } catch {
        if (current === generation) {
          curation('paused', 'Could not check curated output. Your CSV downloads are unaffected.');
        }
      }
    }

    check();
  });
}
