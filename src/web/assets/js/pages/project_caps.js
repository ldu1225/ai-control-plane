/**
 * Project Spend Caps: dedicated top-level governance page for per-project monthly AI hard caps
 * across Gemini Platform (Vertex AI), Antigravity and Gemini Enterprise, with per-project
 * service account exemption (SA exempt vs. SA also stopped).
 */
import { h, mount } from '../core/dom.js';
import { t } from '../core/i18n.js';
import { store } from '../core/state.js';
import { pageHeader, button } from '../core/components.js';
import { projectCapsTabSection } from './antigravity.js';

export default async function render(ctx) {
  const capsBtn = button({
    label: t('AI Usage & Spend Caps'),
    icon: 'sliders',
    onClick: () => ctx.navigate('#/antigravity'),
  });
  const header = pageHeader({
    title: t('Project Spend Caps'),
    desc: t('Set monthly AI spend hard caps per project to block Gemini Platform, Antigravity or Gemini Enterprise with IAM Deny v2, and choose whether service accounts stay exempt.'),
    actions: [capsBtn],
  });
  // Mount projectCapsTabSection directly so /project-caps loads in a single request without
  // serially blocking on the heavier /governance/antigravity/status endpoint or double-flashing skeletons.
  const bootCcy = store.boot && store.boot.currency;
  const fallbackStatus = bootCcy ? { policy: { currency: bootCcy } } : null;
  const body = h('div', { class: 'stack-lg' }, projectCapsTabSection(ctx, fallbackStatus));
  mount(ctx.root, header, body);
  return null;
}
