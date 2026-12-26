/**
 * Hash router for the portal.
 *
 * Every page has a container already in index.html. The Upload page is left
 * alone -- app.js owns that markup and queries it at load -- so it has no
 * module and is never re-rendered. Other pages lazy-import their module the
 * first time they are opened.
 */

import { SessionError, warehouseEnabled } from './api.js';
import { stateBlock, clear, el } from './ui.js';
import { initTimeline } from './timeline.js';
import { streamArt } from './stream.js';

const ROUTES = {
  dashboard: { title: 'Dashboard', load: () => import('./pages/dashboard.js') },
  pipeline: { title: 'Pipeline', load: () => import('./pages/pipeline.js') },
  upload: { title: 'Upload' },
  lake: { title: 'Data Lake', load: () => import('./pages/lake.js') },
  warehouse: { title: 'Warehouse', load: () => import('./pages/warehouse.js') },
  analytics: { title: 'Analytics', load: () => import('./pages/analytics.js') },
  lineage: { title: 'Lineage', load: () => import('./pages/lineage.js') },
  metadata: { title: 'Metadata', load: () => import('./pages/metadata.js') },
  monitoring: { title: 'Monitoring', load: () => import('./pages/monitoring.js') },
  cost: { title: 'Cost', load: () => import('./pages/cost.js') },
  architecture: { title: 'Architecture', load: () => import('./pages/architecture.js') },
  infrastructure: { title: 'Infrastructure', load: () => import('./pages/infrastructure.js') },
};

const DEFAULT_ROUTE = 'upload';

const title = document.querySelector('#page-title');
const sidebar = document.querySelector('#sidebar');
const navToggle = document.querySelector('#nav-toggle');
const navScrim = document.querySelector('#nav-scrim');
const quickActions = document.querySelector('#quick-actions');

/** Routes whose module has already run, so revisiting does not re-fetch. */
const rendered = new Set();

function currentRoute() {
  const name = location.hash.replace(/^#\/?/, '').split('?')[0];
  if (name === 'warehouse' && !warehouseEnabled) {
    history.replaceState(null, '', `#/${DEFAULT_ROUTE}`);
    return DEFAULT_ROUTE;
  }
  return ROUTES[name] ? name : DEFAULT_ROUTE;
}

function container(name) {
  return document.querySelector(`#page-${name}`);
}

function showOnly(name) {
  for (const page of document.querySelectorAll('.page')) {
    page.hidden = page.id !== `page-${name}`;
  }
  for (const link of document.querySelectorAll('.nav-link')) {
    const active = link.dataset.route === name;
    link.classList.toggle('is-active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
}

async function renderPage(name) {
  const route = ROUTES[name];
  const target = container(name);
  if (!route.load || !target || rendered.has(name)) return;

  clear(target).append(stateBlock('loading', `Loading ${route.title.toLowerCase()}…`));

  try {
    const module = await route.load();
    clear(target);
    await module.render(target);
    rendered.add(name);
  } catch (error) {
    clear(target);
    if (error instanceof SessionError) {
      target.append(stateBlock('signed-out', error.message,
        el('a', { class: 'button button-secondary', href: '#/upload', text: 'Go to sign in' })));
    } else {
      target.append(stateBlock('error', error.message || 'Something went wrong.',
        el('button', {
          class: 'button button-secondary',
          type: 'button',
          text: 'Retry',
          onclick: () => { rendered.delete(name); renderPage(name); },
        })));
    }
  }
}

function navigate() {
  const name = currentRoute();
  showOnly(name);
  title.textContent = ROUTES[name].title;
  document.title = `StreamForge | ${ROUTES[name].title}`;
  setNav(false);
  renderPage(name);
}

function setNav(open, restoreFocus = false) {
  sidebar.classList.toggle('is-open', open);
  navScrim.hidden = !open;
  navToggle.setAttribute('aria-expanded', String(open));
  if (open) sidebar.querySelector('[aria-current="page"]')?.focus();
  else if (restoreFocus) navToggle.focus();
}

navToggle.addEventListener('click', () => setNav(!sidebar.classList.contains('is-open'), true));
navScrim.addEventListener('click', () => setNav(false, true));
quickActions.addEventListener('click', (event) => {
  if (event.target.closest('a')) quickActions.hidePopover();
});
sidebar.addEventListener('click', (event) => {
  if (event.target.closest('a') && sidebar.classList.contains('is-open')) setNav(false, true);
});
window.addEventListener('keydown', (event) => {
  if (event.key !== 'Escape') return;
  const flyout = typeof quickActions.hidePopover === 'function' && document.querySelector('.flyout:popover-open');
  if (flyout) {
    event.preventDefault();
    flyout.hidePopover();
    document.querySelector(`[popovertarget="${flyout.id}"]:not([popovertargetaction="hide"])`)?.focus();
  } else if (sidebar.classList.contains('is-open')) {
    setNav(false, true);
  }
});

// A fresh sign-in invalidates whatever the pages rendered while signed out.
// navigate() rather than renderPage() so the correct container is shown too.
window.addEventListener('streamforge:signedin', () => {
  rendered.clear();
  navigate();
});

window.addEventListener('hashchange', navigate);
for (const link of document.querySelectorAll('[data-requires-warehouse]')) {
  link.hidden = !warehouseEnabled;
}
document.querySelector('#hero-stream').append(streamArt({ id: 'hero', rejectedShare: 0.1 }));
initTimeline();
navigate();
