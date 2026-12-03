/**
 * Overview: cross-module governance posture.
 */
import { h, append, mount } from '../core/dom.js';
import { icon } from '../core/icons.js';
import { t } from '../core/i18n.js';
import { fmt, isNum, DASH } from '../core/format.js';
import { api } from '../core/api.js';
import { isModuleEnabled, rangeParams } from '../core/state.js';
import { pageHeader, kpi, card, badge, button, segmented, dataTable, statusBadge, userCell, emptyState, load } from '../core/components.js';
import { serverText } from '../core/messages.js';
import { lineChart, barChart, donutChart, proportionBar, fromTimeline, TONES, colorAt } from '../core/charts.js';
import { pageFlow, fetchRange, rangeText, deltaOf, chartCard, mountCharts, openUserDrawer, actionCell } from './_shared.js';
import { widgetBoard } from '../core/widgets.js';

export default async function render(ctx) {
  // Personal widgets board lives cleanly at the bottom and stays hidden until at least one widget is pinned.
  const board = widgetBoard({ page: 'overview', signal: ctx.signal, navigate: ctx.navigate, hideWhenEmpty: true });
  const headerActions = [
    board ? button({
      label: t('Add widget'),
      icon: 'plus',
      variant: 'secondary',
      title: t('Add a Telemetry Extensions widget to the bottom of Overview'),
      onClick: () => board.openPicker(),
    }) : null,
    isModuleEnabled('analyst') ? button({ label: t('Ask AI Analyst'), icon: 'spark', onClick: () => ctx.navigate('#/analyst') }) : null,
  ].filter(Boolean);

  const header = pageHeader({
    title: t('Overview'),
    desc: t('Governance posture across Gemini Enterprise, Gemini Platform, models and cloud spend.'),
    actions: headerActions.length ? headerActions : null,
  });
  return pageFlow(ctx, {
    header,
    kpiCount: 8,
    blocks: 2,
    fetcher: () => fetchRange(ctx, '/api/v1/overview/summary'),
    render: (body, d) => renderOverview(ctx, body, d, board),
  });
}

function sumSeries(timeline) {
  if (!timeline || !timeline.series) return [];
  const n = (timeline.buckets || []).length;
  const out = new Array(n).fill(0);
  timeline.series.forEach((sr) => (sr.values || []).forEach((v, i) => { out[i] += isNum(v) ? v : 0; }));
  return out;
}

function seriesValues(timeline, key) {
  const sr = timeline && (timeline.series || []).find((x) => x.key === key);
  return sr ? sr.values : [];
}

function renderOverview(ctx, body, d, board) {
  const k = d.kpis || {};
  const spend = k.aiSpend || {};
  const ccy = spend.currency || 'USD';
  const lic = k.licenses || {};
  const agents = k.agents || {};
  const nav = (hash) => () => ctx.navigate(hash);

  const kpis = h('div', { class: 'kpi-grid' },
    kpi({
      label: t('Active users'), value: fmt.int(k.activeUsers && k.activeUsers.value), delta: deltaOf(k.activeUsers),
      disabled: k.activeUsers && k.activeUsers.disabled,
      meta: isNum(lic.purchased) ? h('span', null, t('{a} of {p} seats assigned', { a: fmt.int(lic.assigned), p: fmt.int(lic.purchased) })) : null,
      tip: t('Distinct people who submitted prompts or used agents in Gemini Enterprise during the period.'),
      onClick: nav('#/gemini-enterprise'),
    }),
    kpi({
      label: t('Prompts'), value: fmt.int(k.prompts && k.prompts.value), delta: deltaOf(k.prompts), disabled: k.prompts && k.prompts.disabled,
      tip: t('User prompts submitted in Gemini Enterprise, excluding internal system messages.'), onClick: nav('#/gemini-enterprise'),
    }),
    kpi({
      label: t('Model tokens'), value: fmt.compact(k.modelTokens && k.modelTokens.value), delta: deltaOf(k.modelTokens),
      disabled: k.modelTokens && k.modelTokens.disabled,
      meta: k.modelTokens && k.modelTokens.source ? h('span', null, k.modelTokens.source === 'monitoring' ? t('Cloud Monitoring') : (k.modelTokens.source === 'logs' ? t('Usage logs (Caps API)') : t('Billing export'))) : null,
      spark: sumSeries(d.tokenTrend), sparkColor: TONES.violet,
      tip: t('Input and output tokens consumed by all enabled models in the catalog.'), onClick: nav('#/models'),
    }),
    kpi({
      label: spend.hasCredits ? t('AI and cloud spend (net)') : t('AI and cloud spend'),
      value: fmt.currency(spend.hasCredits ? spend.net : spend.gross, ccy, { compact: true }),
      delta: isNum(spend.previousNet) && isNum(spend.net) && spend.previousNet !== 0 ? (spend.net - spend.previousNet) / Math.abs(spend.previousNet) : null,
      goodWhen: 'down', disabled: spend.disabled,
      meta: spend.hasCredits ? h('span', null, t('{c} credits applied', { c: fmt.currency(spend.credits, ccy) })) : (spend.estimated ? h('span', null, t('Token-estimated')) : null),
      spark: seriesValues(d.spendTrend, spend.hasCredits ? 'net' : 'gross'), sparkColor: TONES.teal,
      tip: spend.estimated
        ? t('Estimated from observed token usage multiplied by official Google token prices, converted with the synced exchange rate.')
        : t('Billing export cost for the period. Net cost subtracts credits only when credit rows exist.'),
      onClick: nav('#/finops'),
    }),
    kpi({
      label: t('Model Armor blocks'), value: fmt.int(k.armorBlocks && k.armorBlocks.value), delta: deltaOf(k.armorBlocks), goodWhen: 'down',
      disabled: k.armorBlocks && k.armorBlocks.disabled,
      meta: k.armorBlocks && isNum(k.armorBlocks.operations) ? h('span', null, t('of {n} sanitize operations', { n: fmt.int(k.armorBlocks.operations) })) : null,
      spark: seriesValues(d.armorTrend, 'blocked'), sparkColor: TONES.danger,
      tip: t('Prompts and responses blocked by Model Armor policies.'), onClick: nav('#/model-armor'),
    }),
    kpi({
      label: t('Registered agents'), value: fmt.int(agents.total), disabled: agents.disabled,
      meta: isNum(agents.deprecationCandidates) ? h('span', null, t('{n} deprecation candidates', { n: fmt.int(agents.deprecationCandidates) })) : null,
      tip: t('Agents registered in Agent Engine and Gemini Enterprise, plus agents observed in activity logs.'), onClick: nav('#/registry'),
    }),
    isModuleEnabled('notebooklm') ? kpi({
      label: t('Gemini Notebook prompts'), value: fmt.int(k.notebooklmPrompts && k.notebooklmPrompts.value), delta: deltaOf(k.notebooklmPrompts),
      disabled: k.notebooklmPrompts && k.notebooklmPrompts.disabled, onClick: nav('#/notebooklm'),
    }) : null,
    isModuleEnabled('antigravity') ? kpi({
      label: t('Antigravity tokens'), value: fmt.compact(k.antigravityTokens && k.antigravityTokens.value), delta: deltaOf(k.antigravityTokens),
      disabled: k.antigravityTokens && k.antigravityTokens.disabled,
      meta: k.antigravityTokens && isNum(k.antigravityTokens.users) ? h('span', null, t('{n} users', { n: fmt.int(k.antigravityTokens.users) })) : null,
      onClick: nav('#/antigravity'),
    }) : null);
  body.append(kpis);

  // Unified commercial-grade AI Budget & Caps Governance Command Center
  if (isModuleEnabled('antigravity')) {
    body.append(governanceCommandCenter(ctx, nav));
  }

  const row1 = h('div', { class: 'grid' });
  const spendCard = chartCard({
    title: t('Spend trend'), subtitle: rangeText(),
    source: spend.estimated ? t('Token usage \u00d7 official pricing') : t('Cloud Billing export'),
    build: (host) => lineChart(host, {
      ...fromTimeline(d.spendTrend, { names: { gross: t('Gross cost'), net: t('Net cost') }, colors: { gross: TONES.info, net: TONES.teal } }),
      yFormat: (v) => fmt.currency(v, ccy, { compact: true }), valueFormat: (v) => fmt.currency(v, ccy), height: 250,
    }),
  });
  spendCard.classList.add('span-7');
  const tokenCard = chartCard({
    title: t('Token usage by model'), subtitle: rangeText(), source: k.modelTokens && k.modelTokens.source === 'monitoring' ? t('Cloud Monitoring') : (k.modelTokens && k.modelTokens.source === 'logs' ? t('Usage logs (Caps API)') : t('Cloud Billing export')),
    actions: button({ label: t('Models'), size: 'xs', variant: 'ghost', iconRight: 'arrow-right', onClick: nav('#/models') }),
    build: (host) => barChart(host, { ...fromTimeline(d.tokenTrend), stacked: true, height: 250, valueFormat: fmt.compact }),
  });
  tokenCard.classList.add('span-5');
  body.append(row1);
  mountCharts(row1, [spendCard, tokenCard]);

  const row2 = h('div', { class: 'grid' });
  const armorCard = chartCard({
    title: t('Security posture'), subtitle: t('Model Armor sanitize operations'), source: 'modelarmor_googleapis_com_sanitize_operations',
    build: (host) => {
      const tl = d.armorTrend;
      if (!tl) return;
      const ops = seriesValues(tl, 'operations');
      const blocked = seriesValues(tl, 'blocked');
      barChart(host, {
        buckets: tl.buckets, granularity: tl.granularity, stacked: true, integer: true, height: 220,
        series: [
          { key: 'allowed', name: t('Allowed'), values: ops.map((v, i) => Math.max(0, (v || 0) - (blocked[i] || 0))), color: TONES.neutral },
          { key: 'blocked', name: t('Blocked'), values: blocked, color: TONES.danger },
        ],
      });
    },
  });
  armorCard.classList.add('span-4');
  const agentCard = chartCard({
    title: t('Agent lifecycle'), subtitle: t('Based on last activity'),
    build: (host) => donutChart(host, {
      items: [
        { label: t('Active'), value: agents.active, color: TONES.success },
        { label: t('Idle'), value: agents.idle, color: TONES.warning },
        { label: t('Deprecation candidate'), value: agents.deprecationCandidates, color: TONES.danger },
      ],
      centerValue: fmt.int(agents.total), centerLabel: t('agents'), size: 150,
      emptyText: isNum(agents.total) ? undefined : t('Data source unavailable'),
    }),
  });
  agentCard.classList.add('span-4');
  const unavailableState = () => emptyState({ icon: 'alert-triangle', tone: 'warning', title: t('Data source unavailable'), body: t('See the data source notices above.'), compact: true });
  const usersCard = card({
    title: t('Most active users'), subtitle: rangeText(), flush: true,
    actions: button({ label: t('Users'), size: 'xs', variant: 'ghost', iconRight: 'arrow-right', onClick: nav('#/users') }),
    body: d.topUsers == null ? unavailableState() : (d.topUsers.length ? dataTable({
      columns: [
        { key: 'email', label: t('User'), render: (r) => userCell(r.email, isNum(r.antigravityTokens) && r.antigravityTokens > 0 ? `${t('AG tokens')} ${fmt.compact(r.antigravityTokens)}` : null, { compact: true }) },
        { key: 'prompts', label: t('Prompts'), align: 'num', format: fmt.int },
      ],
      rows: d.topUsers, searchable: false, pageSize: 6, initialSort: { key: 'prompts', dir: 'desc' },
      onRowClick: (r) => r.uid && openUserDrawer(r.uid, { email: r.email }),
    }) : emptyState({ icon: 'users', title: t('No user activity'), body: t('No user activity was recorded in this period.'), compact: true })),
  });
  usersCard.classList.add('span-4');
  body.append(row2);
  mountCharts(row2, [armorCard, agentCard, usersCard]);

  const row3 = h('div', { class: 'grid' });
  const actionsCard = card({
    title: t('Recent governance actions'), subtitle: t('Administrative changes recorded in Cloud Logging'), flush: true,
    source: 'logs/agy-admin%2Fadmin_actions',
    body: d.recentActions == null ? unavailableState() : (d.recentActions.length ? dataTable({
      columns: [
        { key: 'time', label: t('Time'), render: (r) => fmt.dateTime(r.time), value: (r) => r.time },
        { key: 'actor', label: t('Actor'), render: (r) => h('span', { class: 'truncate', title: r.actor || '' }, r.actor || DASH) },
        { key: 'action', label: t('Action'), render: (r) => actionCell(r.action) },
        { key: 'target', label: t('Target'), wrap: true },
        { key: 'result', label: t('Result'), render: (r) => statusBadge(r.result, { size: 'sm' }) },
      ],
      rows: d.recentActions, searchable: false, pageSize: 6,
    }) : emptyState({ icon: 'sliders', title: t('No governance actions yet'), body: t('Cap enforcement, allow and disallow actions will appear here.'), compact: true })),
  });
  actionsCard.classList.add('span-8');
  const healthHost = h('div');
  const healthCard = card({ title: t('Data source health'), subtitle: t('Connectivity of the configured Google Cloud sources'), body: healthHost });
  healthCard.classList.add('span-4');
  append(row3, [actionsCard, healthCard]);
  body.append(row3);
  if (board) body.append(board);
  load(healthHost, () => api.get('/api/v1/health', null, { signal: ctx.signal }), (res) => {
    const checks = res.data.checks || [];
    append(healthHost, [h('div', { class: 'checklist' }, checks.map((c) => h('div', { class: 'check-item' },
      statusBadge(c.status, { size: 'sm' }),
      h('div', { class: 'ci-text' }, h('div', null, t(c.label || c.id)), c.detail ? h('div', { class: 'ci-sub' }, serverText(c.detail)) : null))))]);
  }, { skeletonKind: 'lines', signal: ctx.signal });
  return null;
}

function isBlockedUser(u) {
  const st = u && u.state;
  return st === 'CAPPED_BY_TOOL' || st === 'BLOCKED_BY_ADMIN' || st === 'ALL_AI_BLOCKED'
    || st === 'CAPPED' || st === 'BLOCKED' || st === 'ENFORCEABLE_CAPPED' || st === 'ENFORCEABLE_BLOCKED'
    || Boolean(u && u.aiBlocked && u.aiBlocked.active);
}

function effectiveUserCostCap(u, policy) {
  const userCaps = (u && (u.caps || u.effectiveCap)) || null;
  if (userCaps && isNum(userCaps.costCap) && userCaps.costCap > 0) return Number(userCaps.costCap);
  if (policy && isNum(policy.costCap) && policy.costCap > 0) return Number(policy.costCap);
  return 0;
}

function userCapPct(u, policy) {
  if (isNum(u && u.utilizationPct)) return u.utilizationPct;
  if (isNum(u && u.capUtilization)) return u.capUtilization * 100;
  if (isNum(u && u.capUsage)) return u.capUsage * 100;
  const effCost = effectiveUserCostCap(u, policy);
  if (effCost > 0 && isNum(u && u.estimatedCost)) return (u.estimatedCost / effCost) * 100;
  return null;
}

function governanceCommandCenter(ctx, nav) {
  const bodyHost = h('div', { class: 'ov-gcc-host' });
  const headerMeta = h('div', { class: 'ov-gcc-meta' });

  const c = card({
    cls: 'ov-gcc-card',
    title: t('AI budget & cap governance'),
    subtitle: headerMeta,
    actions: button({ label: t('Manage caps'), size: 'xs', variant: 'secondary', iconRight: 'arrow-right', onClick: nav('#/antigravity') }),
    body: bodyHost,
  });

  const fetcher = async () => {
    const rp = rangeParams();
    const projParams = {};
    if (rp.start) projParams.start = rp.start;
    if (rp.end) projParams.end = rp.end;
    const [stRes, pcRes] = await Promise.allSettled([
      api.get('/api/v1/governance/antigravity/status', null, { signal: ctx.signal }),
      api.get('/api/v1/governance/antigravity/project-caps', projParams, { signal: ctx.signal }),
    ]);
    if (stRes.status === 'rejected' && pcRes.status === 'rejected') {
      throw stRes.reason;
    }
    return {
      data: {
        status: stRes.status === 'fulfilled' ? (stRes.value && stRes.value.data) || {} : null,
        projectCaps: pcRes.status === 'fulfilled' ? (pcRes.value && pcRes.value.data) || {} : null,
      },
    };
  };

  load(bodyHost, fetcher, (res) => {
    const payload = (res && res.data) || {};
    const s = payload.status || {};
    const pc = payload.projectCaps || {};
    const policy = s.policy || {};
    const totals = s.totals || {};
    const enf = s.enforcement || {};
    const ccy = pc.currency || policy.currency || 'USD';
    const users = Array.isArray(s.users) ? s.users : [];
    const userByEmail = new Map(users.map((u) => [String(u.email || '').toLowerCase(), u]));
    const projects = Array.isArray(pc.projects) ? pc.projects : [];
    const projById = new Map(projects.map((p) => [String(p.projectId || '').toLowerCase(), p]));
    const projSummary = pc.summary || {};
    const trends = pc.trends && Array.isArray(pc.trends.buckets) ? pc.trends : null;
    const groupsTotal = (s.groupsSummary && isNum(s.groupsSummary.total)) ? s.groupsSummary.total : 0;

    // Header policy metadata pills (compact, unambiguous)
    const defaultCostCap = isNum(policy.costCap) && policy.costCap > 0 ? Number(policy.costCap) : 0;
    const capPolicyLabel = defaultCostCap > 0
      ? t('Default cap {cap}/user', { cap: fmt.currency(defaultCostCap, ccy) })
      : (isNum(policy.tokenCap) && policy.tokenCap > 0
        ? t('Default cap {cap}', { cap: `${fmt.compact(policy.tokenCap)} ${t('tokens')}` })
        : t('Default cap: Unlimited'));
    const enfAuto = (enf.mode || policy.enforcementMode) === 'auto';
    const nextReset = policy.nextReset || (s.period && s.period.resetAt) || null;
    mount(headerMeta,
      badge(enfAuto ? t('Auto-suspend active') : t('Manual review mode'), enfAuto ? 'success' : 'warning', { dot: true, size: 'sm' }),
      h('span', { class: 'ov-gcc-meta-sep' }, '\u00b7'),
      h('span', { class: 'ov-gcc-meta-item tabular' }, capPolicyLabel),
      groupsTotal > 0 ? h('span', { class: 'ov-gcc-meta-sep' }, '\u00b7') : null,
      groupsTotal > 0 ? h('span', { class: 'ov-gcc-meta-item tabular' }, t('{n} groups', { n: fmt.int(groupsTotal) })) : null,
      nextReset ? h('span', { class: 'ov-gcc-meta-sep' }, '\u00b7') : null,
      nextReset ? h('span', { class: 'ov-gcc-meta-item tabular' }, `${t('Next reset')} ${fmt.dateTime(nextReset)}`) : null);

    // ------------------------------------------------------------------
    // Section A: 4 Executive Governance KPI Tiles (Crystal-clear scope!)
    // ------------------------------------------------------------------
    let totalUserBudget = 0;
    let totalUserSpent = 0;
    let cappedUserCount = 0;
    let uniformDefaultCap = defaultCostCap > 0;
    let blockedUsers = 0;
    let nearCapUsers = 0;
    let activeUsers = 0;
    let inactiveUsers = 0;

    users.forEach((u) => {
      const uCap = effectiveUserCostCap(u, policy);
      if (uCap > 0) {
        totalUserBudget += uCap;
        cappedUserCount += 1;
        if (Math.abs(uCap - defaultCostCap) > 0.005) uniformDefaultCap = false;
      } else if (defaultCostCap > 0) {
        uniformDefaultCap = false;
      }
      totalUserSpent += isNum(u.estimatedCost) ? Number(u.estimatedCost) : 0;
      const pct = userCapPct(u, policy);
      if (isBlockedUser(u)) blockedUsers += 1;
      else if (u.overCap || (isNum(pct) && pct >= 80)) nearCapUsers += 1;
      else if ((Number(u.tokens || 0) > 0) || (Number(u.requests || 0) > 0) || (Number(u.estimatedCost || 0) > 0)) activeUsers += 1;
      else inactiveUsers += 1;
    });
    if (isNum(totals.estimatedCost) && totals.estimatedCost > totalUserSpent) {
      totalUserSpent = Number(totals.estimatedCost);
    }

    const makeGauge = (ratio, tone) => {
      const fill = h('div', { class: ['ov-gcc-gauge-fill', tone] });
      fill.style.setProperty('width', `${Math.max(0, Math.min(100, ratio * 100))}%`);
      return h('div', { class: 'ov-gcc-gauge', role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': 100, 'aria-valuenow': Math.round(Math.min(100, ratio * 100)) }, fill);
    };

    // Tile 1: Personal Cap Budget Remaining (with explicit formula so customers ALWAYS know what the budget is!)
    let tile1;
    if (totalUserBudget > 0) {
      const usedPct = (totalUserSpent / totalUserBudget) * 100;
      const rem = totalUserBudget - totalUserSpent;
      const over = rem < 0;
      const tone = over ? 'danger' : (usedPct >= 80 ? 'warning' : 'info');
      const scopeDesc = uniformDefaultCap && cappedUserCount > 0
        ? t('{n} users \u00d7 {cap} default cap \u00b7 current period', { n: fmt.int(cappedUserCount), cap: fmt.currency(defaultCostCap, ccy) })
        : t('Sum of {n} capped users \u00b7 current period', { n: fmt.int(cappedUserCount) });
      tile1 = h('div', { class: ['ov-gcc-tile', over ? 'tone-danger' : ''] },
        h('div', { class: 'ov-gcc-tile-head' },
          h('span', { class: 'ov-gcc-tile-label' }, over ? t('User cap budget exceeded') : t('User cap budget remaining')),
          badge(`${usedPct < 1 && totalUserSpent > 0 ? usedPct.toFixed(1) : Math.round(usedPct)}% ${t('used')}`, tone, { size: 'sm' })),
        h('div', { class: ['ov-gcc-tile-val tabular', over ? 'is-danger' : ''] },
          over ? t('Over +{v}', { v: fmt.currency(Math.abs(rem), ccy) }) : fmt.currency(rem, ccy)),
        makeGauge(totalUserSpent / totalUserBudget, tone),
        h('div', { class: 'ov-gcc-tile-sub tabular' },
          `${t('Spent')} ${fmt.currency(totalUserSpent, ccy)} / ${t('Total cap')} ${fmt.currency(totalUserBudget, ccy)}`),
        h('div', { class: 'ov-gcc-tile-scope' }, scopeDesc));
    } else {
      tile1 = h('div', { class: 'ov-gcc-tile' },
        h('div', { class: 'ov-gcc-tile-head' },
          h('span', { class: 'ov-gcc-tile-label' }, t('User cap budget')),
          badge(t('No limit'), 'neutral', { size: 'sm' })),
        h('div', { class: 'ov-gcc-tile-val' }, t('Unlimited')),
        h('div', { class: 'ov-gcc-tile-sub tabular' }, `${t('Current period usage')} ${fmt.currency(totalUserSpent, ccy)}`),
        h('div', { class: 'ov-gcc-tile-scope' }, t('No per-user cost cap set \u00b7 {n} users tracked', { n: fmt.int(users.length) })));
    }

    // Tile 2: Project Monthly Hard Caps (compare capped projects' spend ONLY against capped projects' budget!)
    const cappedProjects = projects.filter((p) => p && p.hasCap && isNum(p.amount) && p.amount > 0);
    const projCapped = cappedProjects.length || Number(projSummary.capped || 0);
    const projTotal = Number(projSummary.total || projects.length || 0);
    const projPaused = Number(projSummary.paused || 0);
    const projBudget = cappedProjects.length
      ? cappedProjects.reduce((acc, p) => acc + Number(p.amount || 0), 0)
      : Number(projSummary.totalBudget || 0);
    const cappedProjSpent = cappedProjects.length
      ? cappedProjects.reduce((acc, p) => acc + (isNum(p.spent) ? Number(p.spent) : 0), 0)
      : Number(projSummary.totalSpent || 0);
    let tile2;
    if (projCapped > 0 && projBudget > 0) {
      const pPct = (cappedProjSpent / projBudget) * 100;
      const pRem = projBudget - cappedProjSpent;
      const pOver = pRem < 0 || projPaused > 0;
      const pTone = pOver ? 'danger' : (pPct >= 80 ? 'warning' : 'teal');
      const cappedNames = cappedProjects.length <= 2 ? cappedProjects.map((p) => p.projectId).join(', ') : '';
      tile2 = h('div', { class: ['ov-gcc-tile', pOver ? 'tone-danger' : ''] },
        h('div', { class: 'ov-gcc-tile-head' },
          h('span', { class: 'ov-gcc-tile-label' }, pOver ? t('Project hard cap exceeded') : t('Project hard cap remaining')),
          projPaused > 0
            ? badge(t('{n} paused', { n: fmt.int(projPaused) }), 'danger', { dot: true, size: 'sm' })
            : badge(`${Math.round(pPct)}% ${t('used')}`, pTone, { size: 'sm' })),
        h('div', { class: ['ov-gcc-tile-val tabular', pOver ? 'is-danger' : ''] },
          pRem < 0 ? t('Over +{v}', { v: fmt.currency(Math.abs(pRem), ccy) }) : fmt.currency(pRem, ccy)),
        makeGauge(cappedProjSpent / projBudget, pTone),
        h('div', { class: 'ov-gcc-tile-sub tabular' },
          `${t('Spent')} ${fmt.currency(cappedProjSpent, ccy)} / ${t('Cap')} ${fmt.currency(projBudget, ccy)}`),
        h('div', { class: 'ov-gcc-tile-scope' },
          cappedNames
            ? t('{names} ({capped}/{total} projects capped)', { names: cappedNames, capped: fmt.int(projCapped), total: fmt.int(projTotal) })
            : t('{capped} of {total} projects have a monthly hard cap', { capped: fmt.int(projCapped), total: fmt.int(projTotal) })));
    } else {
      tile2 = h('div', { class: 'ov-gcc-tile' },
        h('div', { class: 'ov-gcc-tile-head' },
          h('span', { class: 'ov-gcc-tile-label' }, t('Project monthly hard caps')),
          badge(t('{n} projects', { n: fmt.int(projTotal) }), 'neutral', { size: 'sm' })),
        h('div', { class: 'ov-gcc-tile-val' }, t('Unlimited')),
        h('div', { class: 'ov-gcc-tile-sub tabular' },
          `${t('Selected range spend')} ${fmt.currency(trends ? trends.totals.cost : Number(projSummary.totalSpent || 0), ccy)}`),
        h('div', { class: 'ov-gcc-tile-scope ov-gcc-tile-scope-row' },
          h('span', null, t('No project hard cap configured')),
          h('button', { type: 'button', class: 'ov-gcc-inline-link', onclick: nav('#/antigravity') }, `${t('Configure')} \u2192`)));
    }

    // Tile 3: Blocked Users & Access Posture (Explicit visibility!)
    const tile3 = h('div', { class: ['ov-gcc-tile', blockedUsers > 0 ? 'tone-danger' : ''] },
      h('div', { class: 'ov-gcc-tile-head' },
        h('span', { class: 'ov-gcc-tile-label' }, t('Blocked users')),
        blockedUsers > 0
          ? badge(t('{n} blocked', { n: fmt.int(blockedUsers) }), 'danger', { dot: true, size: 'sm' })
          : badge(t('All clear'), 'success', { dot: true, size: 'sm' })),
      h('div', { class: ['ov-gcc-tile-val tabular', blockedUsers > 0 ? 'is-danger' : 'is-success'] },
        t('{n} people', { n: fmt.int(blockedUsers) })),
      proportionBar([
        { label: t('Blocked / suspended'), value: blockedUsers, color: TONES.danger },
        { label: t('Near / over cap'), value: nearCapUsers, color: TONES.warning },
        { label: t('Active'), value: activeUsers, color: TONES.success },
        { label: t('Inactive'), value: inactiveUsers, color: TONES.neutral },
      ]),
      h('div', { class: 'ov-gcc-tile-sub tabular' },
        t('Active {a} \u00b7 Near cap {w} \u00b7 Inactive {i}', { a: fmt.int(activeUsers), w: fmt.int(nearCapUsers), i: fmt.int(inactiveUsers) })),
      h('div', { class: 'ov-gcc-tile-scope' },
        t('Total {n} governed users \u00b7 IAM Deny enforcement', { n: fmt.int(users.length) })));

    // Tile 4: Selected Period AI Estimated Cost (100% synchronized with the interactive chart below!)
    const tCost = trends ? Number(trends.totals.cost || 0) : totalUserSpent;
    const tTok = trends ? Number(trends.totals.tokens || 0) : Number(totals.tokens || 0);
    const tReqs = trends ? Number(trends.totals.requests || 0) : Number(totals.requests || 0);
    const cntP = trends && trends.counts ? trends.counts.projects : projects.length;
    const cntU = trends && trends.counts ? trends.counts.users : activeUsers;
    const cntM = trends && trends.counts ? trends.counts.models : 0;

    const tile4 = h('div', { class: 'ov-gcc-tile' },
      h('div', { class: 'ov-gcc-tile-head' },
        h('span', { class: 'ov-gcc-tile-label' }, t('Estimated AI spend (period)')),
        badge(`${fmt.compact(tTok)} ${t('tokens')}`, 'info', { size: 'sm' })),
      h('div', { class: 'ov-gcc-tile-val tabular' }, fmt.currency(tCost, ccy)),
      h('div', { class: 'ov-gcc-tile-sub tabular' },
        t('{p} projects \u00b7 {u} users \u00b7 {m} models', { p: fmt.int(cntP), u: fmt.int(cntU), m: fmt.int(cntM) })),
      h('div', { class: 'ov-gcc-tile-scope' },
        `${rangeText()} \u00b7 ${t('{n} requests', { n: fmt.int(tReqs) })}`));

    const kpiStrip = h('div', { class: 'ov-gcc-kpis' }, tile1, tile2, tile3, tile4);

    // ------------------------------------------------------------------
    // Section B: Interactive Multi-Axis Governance Explorer
    // Switch dynamically between Project / User / Model × Cost / Tokens / Requests × Bar / Line / Area
    // and cherry-pick individual items to compare or isolate!
    // ------------------------------------------------------------------
    const dimMap = {
      project: { label: t('By project'), items: trends ? (trends.byProject || []) : [] },
      user: { label: t('By user'), items: trends ? (trends.byUser || []) : [] },
      model: { label: t('By model'), items: trends ? (trends.byModel || []) : [] },
    };
    const defaultDim = dimMap.project.items.length ? 'project'
      : (dimMap.user.items.length ? 'user' : 'model');

    const expState = {
      dim: defaultDim,
      metric: 'cost', // 'cost' | 'tokens' | 'requests'
      chartStyle: 'stackedBar', // 'stackedBar' | 'line' | 'stackedArea'
      selected: new Set(), // empty = all items
    };

    const explorerHost = h('div', { class: 'ov-gcc-explorer' });
    const toolbarHost = h('div', { class: 'ov-gcc-toolbar' });
    const pickerHost = h('div', { class: 'ov-gcc-picker' });
    const stageHost = h('div', { class: 'ov-gcc-stage' });
    const chartPane = h('div', { class: 'ov-gcc-chart-pane' });
    const rankPane = h('div', { class: 'ov-gcc-rank-pane' });
    stageHost.append(chartPane, rankPane);
    explorerHost.append(toolbarHost, pickerHost, stageHost);

    const metricTotalKey = (m) => (m === 'cost' ? 'totalCost' : (m === 'tokens' ? 'totalTokens' : 'totalRequests'));
    const fmtMetric = (v, m, compact = false) => {
      if (m === 'cost') return fmt.currency(v, ccy, compact ? { compact: true } : {});
      if (m === 'tokens') return fmt.compact(v);
      return fmt.int(v);
    };

    const renderExplorer = () => {
      // Toolbar: Dimension + Metric + Chart Style segmented controls
      const dimSeg = segmented([
        { value: 'project', label: t('By project') },
        { value: 'user', label: t('By user') },
        { value: 'model', label: t('By model') },
      ], expState.dim, (v) => {
        expState.dim = v;
        expState.selected.clear();
        renderExplorer();
      }, { label: t('Breakdown dimension') });

      const metricSeg = segmented([
        { value: 'cost', label: t('Cost') },
        { value: 'tokens', label: t('Tokens') },
        { value: 'requests', label: t('Requests') },
      ], expState.metric, (v) => {
        expState.metric = v;
        renderExplorer();
      }, { label: t('Metric') });

      const styleSeg = segmented([
        { value: 'stackedBar', label: t('Stacked bar') },
        { value: 'line', label: t('Trend line') },
        { value: 'stackedArea', label: t('Stacked area') },
      ], expState.chartStyle, (v) => {
        expState.chartStyle = v;
        renderExplorer();
      }, { label: t('Chart type') });

      mount(toolbarHost,
        h('div', { class: 'ov-gcc-tb-left' }, dimSeg),
        h('div', { class: 'ov-gcc-tb-right' }, metricSeg, styleSeg));

      const rawItems = (dimMap[expState.dim] && dimMap[expState.dim].items) || [];
      const tKey = metricTotalKey(expState.metric);
      // Sort items by active metric while preserving deterministic color assignment
      const coloredItems = rawItems
        .map((it, idx) => ({
          ...it,
          displayName: it.isOther ? t('Other') : (it.name || it.key),
          color: it.isOther ? TONES.neutral : colorAt(idx),
          metricTotal: Number(it[tKey] || 0),
        }))
        .sort((a, b) => (a.isOther ? 1 : 0) - (b.isOther ? 1 : 0) || (b.metricTotal - a.metricTotal));

      const toggleKey = (key) => {
        if (expState.selected.size === 0) {
          expState.selected.add(key);
        } else if (expState.selected.has(key)) {
          expState.selected.delete(key);
        } else {
          expState.selected.add(key);
        }
        renderExplorer();
      };

      // Interactive Series Picker Bar (cherry-pick items to isolate or compare!)
      if (coloredItems.length) {
        const allBtn = h('button', {
          type: 'button',
          class: ['ov-gcc-chip', expState.selected.size === 0 ? 'active' : ''],
          'aria-pressed': expState.selected.size === 0 ? 'true' : 'false',
          onclick: () => { expState.selected.clear(); renderExplorer(); },
        }, t('All ({n})', { n: fmt.int(coloredItems.length) }));

        const itemChips = coloredItems.slice(0, 10).map((it) => {
          const active = expState.selected.size === 0 || expState.selected.has(it.key);
          const isolated = expState.selected.has(it.key);
          const sw = h('span', { class: 'ov-gcc-swatch' });
          sw.style.setProperty('background', it.color);
          return h('button', {
            type: 'button',
            class: ['ov-gcc-chip', isolated ? 'isolated' : (active ? 'in-scope' : 'dimmed')],
            'aria-pressed': isolated ? 'true' : 'false',
            title: `${it.displayName} \u00b7 ${fmtMetric(it.metricTotal, expState.metric)}`,
            onclick: () => toggleKey(it.key),
          },
            sw,
            h('span', { class: 'ov-gcc-chip-name' }, it.displayName),
            h('span', { class: 'ov-gcc-chip-val tabular' }, fmtMetric(it.metricTotal, expState.metric, true)));
        });

        mount(pickerHost,
          h('div', { class: 'ov-gcc-picker-chips' }, allBtn, ...itemChips),
          h('span', { class: 'ov-gcc-picker-hint' }, t('Click items to filter or compare')));
      } else {
        pickerHost.replaceChildren();
      }

      // Active series for chart
      const activeItems = expState.selected.size > 0
        ? coloredItems.filter((it) => expState.selected.has(it.key))
        : coloredItems;
      const totalVisible = activeItems.reduce((acc, it) => acc + it.metricTotal, 0);
      const totalAll = coloredItems.reduce((acc, it) => acc + it.metricTotal, 0);

      // Compute optional reference line when a single capped project or capped user is isolated in Cost mode
      let refLine = null;
      if (expState.metric === 'cost' && activeItems.length === 1) {
        const only = activeItems[0];
        if (expState.dim === 'project') {
          const pm = projById.get(only.key);
          const capAmt = isNum(only.capAmount) ? only.capAmount : (pm && isNum(pm.amount) ? pm.amount : null);
          if (isNum(capAmt) && capAmt > 0) {
            refLine = { value: capAmt, label: t('Monthly cap {v}', { v: fmt.currency(capAmt, ccy) }), color: TONES.danger };
          }
        } else if (expState.dim === 'user') {
          const uRow = userByEmail.get(only.key);
          const uCap = uRow ? effectiveUserCostCap(uRow, policy) : 0;
          if (uCap > 0) {
            refLine = { value: uCap, label: t('Personal cap {v}', { v: fmt.currency(uCap, ccy) }), color: TONES.danger };
          }
        }
      }

      // Left Chart Pane
      const dimTitles = {
        project: { cost: t('Daily AI spend by project'), tokens: t('Daily token usage by project'), requests: t('Daily requests by project') },
        user: { cost: t('Daily AI spend by user'), tokens: t('Daily token usage by user'), requests: t('Daily requests by user') },
        model: { cost: t('Daily AI spend by model'), tokens: t('Daily token usage by model'), requests: t('Daily requests by model') },
      };
      const chartTitle = dimTitles[expState.dim][expState.metric];
      const chartHead = h('div', { class: 'ov-gcc-pane-head' },
        h('div', { class: 'ov-gcc-pane-title-wrap' },
          h('span', { class: 'ov-gcc-pane-title' }, chartTitle),
          expState.selected.size > 0
            ? badge(t('{n} selected', { n: fmt.int(expState.selected.size) }), 'info', { size: 'sm' })
            : null,
          refLine ? badge(refLine.label, 'danger', { size: 'sm' }) : null),
        h('div', { class: 'ov-gcc-pane-right' },
          expState.selected.size > 0
            ? button({ label: t('Reset selection'), size: 'xs', variant: 'ghost', onClick: () => { expState.selected.clear(); renderExplorer(); } })
            : null,
          h('span', { class: 'ov-gcc-pane-sum tabular' }, fmtMetric(totalVisible, expState.metric))));

      const chartCanvas = h('div', { class: 'ov-gcc-chart-canvas' });
      mount(chartPane, chartHead, chartCanvas);

      if (!trends || !activeItems.length) {
        mount(chartCanvas, emptyState({
          icon: 'bar-chart',
          compact: true,
          title: pc.adminOnly ? t('Detailed breakdown is admin-only') : t('No usage trend in selected period'),
          body: pc.adminOnly
            ? t('Sign in as an administrator to explore per-project, per-user and per-model governance trends.')
            : t('Select a wider date range above or wait for inference usage logs to arrive.'),
        }));
      } else {
        const series = activeItems.map((it) => ({
          key: it.key,
          name: it.displayName,
          values: it[expState.metric] || [],
          color: it.color,
        }));
        const commonOpts = {
          buckets: trends.buckets,
          granularity: trends.granularity || 'day',
          series,
          height: 268,
          legend: false,
          integer: expState.metric === 'requests',
          yFormat: (v) => fmtMetric(v, expState.metric, true),
          valueFormat: (v) => fmtMetric(v, expState.metric, false),
          referenceLine: refLine,
        };
        if (expState.chartStyle === 'stackedBar') {
          barChart(chartCanvas, { ...commonOpts, stacked: true });
        } else if (expState.chartStyle === 'stackedArea') {
          lineChart(chartCanvas, { ...commonOpts, stacked: true, area: true });
        } else {
          lineChart(chartCanvas, { ...commonOpts, stacked: false, area: series.length <= 2 });
        }
      }

      // Right Synchronized Breakdown & Cap Progress Pane
      const rankTitles = {
        project: t('Project breakdown & caps'),
        user: t('User breakdown & caps'),
        model: t('Model breakdown'),
      };
      const rankList = h('div', { class: 'ov-gcc-rank-list' });
      if (!coloredItems.length) {
        rankList.append(emptyState({ icon: 'layers', compact: true, title: t('No breakdown data') }));
      } else {
        coloredItems.slice(0, 8).forEach((it) => {
          const isSel = expState.selected.size === 0 || expState.selected.has(it.key);
          const isIsolated = expState.selected.has(it.key);
          const sharePct = totalAll > 0 ? (it.metricTotal / totalAll) * 100 : 0;

          const sw = h('span', { class: 'ov-gcc-swatch' });
          sw.style.setProperty('background', it.color);

          // Context-rich right-hand status & bar per dimension
          let barRatio = totalAll > 0 ? (it.metricTotal / totalAll) : 0;
          let barColor = it.color;
          let metaEl = null;
          let actionBtn = null;

          if (expState.dim === 'project' && !it.isOther) {
            const pm = projById.get(it.key);
            const capAmt = isNum(it.capAmount) ? it.capAmount : (pm && isNum(pm.amount) ? pm.amount : null);
            const paused = Boolean(it.paused || (pm && pm.paused));
            if (isNum(capAmt) && capAmt > 0 && expState.metric === 'cost') {
              const pSpend = pm && isNum(pm.spent) ? pm.spent : it.totalCost;
              const uPct = (pSpend / capAmt) * 100;
              barRatio = Math.min(1, uPct / 100);
              barColor = paused || uPct >= 100 ? TONES.danger : (uPct >= 80 ? TONES.warning : it.color);
              metaEl = h('span', { class: ['ov-gcc-rank-sub tabular', paused || uPct >= 100 ? 'is-danger' : ''] },
                paused
                  ? `${t('Paused')} \u00b7 ${fmt.currency(capAmt, ccy)}`
                  : `${Math.round(uPct)}% / ${fmt.currency(capAmt, ccy)}`);
            } else {
              metaEl = h('span', { class: 'ov-gcc-rank-sub tabular' },
                `${t('No limit')} \u00b7 ${sharePct >= 1 ? `${Math.round(sharePct)}%` : `${sharePct.toFixed(1)}%`}`);
            }
          } else if (expState.dim === 'user' && !it.isOther) {
            const uRow = userByEmail.get(it.key);
            const uBlocked = uRow && isBlockedUser(uRow);
            const uPct = uRow ? userCapPct(uRow, policy) : null;
            const uCap = uRow ? effectiveUserCostCap(uRow, policy) : 0;
            if (uBlocked) {
              barColor = TONES.danger;
              metaEl = h('span', { class: 'ov-gcc-rank-sub is-danger' }, t('Blocked'));
            } else if (uCap > 0 && isNum(uPct)) {
              metaEl = h('span', { class: ['ov-gcc-rank-sub tabular', uPct >= 80 ? 'is-warning' : ''] },
                `${t('Cap')} ${Math.round(uPct)}% \u00b7 ${sharePct >= 1 ? `${Math.round(sharePct)}%` : `${sharePct.toFixed(1)}%`}`);
            } else {
              metaEl = h('span', { class: 'ov-gcc-rank-sub tabular' },
                `${fmt.compact(it.totalTokens)} ${t('tokens')} \u00b7 ${sharePct >= 1 ? `${Math.round(sharePct)}%` : `${sharePct.toFixed(1)}%`}`);
            }
            if (uRow && uRow.uid) {
              actionBtn = h('button', {
                type: 'button',
                class: 'ov-gcc-rank-open',
                title: t('Inspect user details'),
                'aria-label': t('Inspect {email}', { email: it.displayName }),
                onclick: (ev) => {
                  ev.stopPropagation();
                  openUserDrawer(uRow.uid, { email: uRow.email, scope: 'antigravity', onChanged: () => ctx.rerender() });
                },
              }, icon('external', { size: 12 }));
            }
          } else {
            metaEl = h('span', { class: 'ov-gcc-rank-sub tabular' },
              `${fmt.compact(it.totalTokens)} \u00b7 ${sharePct >= 1 ? `${Math.round(sharePct)}%` : `${sharePct.toFixed(1)}%`}`);
          }

          const fill = h('div', { class: 'ov-gcc-rank-fill' });
          fill.style.setProperty('width', `${Math.max(it.metricTotal > 0 ? 2 : 0, Math.min(100, barRatio * 100))}%`);
          fill.style.setProperty('background', barColor);

          const rowEl = h('div', {
            class: ['ov-gcc-rank-row', isIsolated ? 'isolated' : (isSel ? '' : 'dimmed')],
            role: 'button',
            tabindex: '0',
            onclick: () => toggleKey(it.key),
            onkeydown: (ev) => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); toggleKey(it.key); } },
          },
            h('div', { class: 'ov-gcc-rank-top' },
              sw,
              h('span', { class: 'ov-gcc-rank-name', title: it.displayName }, it.displayName),
              h('span', { class: 'ov-gcc-rank-val tabular' }, fmtMetric(it.metricTotal, expState.metric)),
              actionBtn),
            h('div', { class: 'ov-gcc-rank-bar-row' },
              h('div', { class: 'ov-gcc-rank-track' }, fill),
              metaEl));
          rankList.append(rowEl);
        });
      }

      mount(rankPane,
        h('div', { class: 'ov-gcc-pane-head' },
          h('span', { class: 'ov-gcc-pane-title' }, rankTitles[expState.dim]),
          h('span', { class: 'cell-sub tabular' }, t('{n} items', { n: fmt.int(coloredItems.length) }))),
        rankList);
    };

    renderExplorer();

    // ------------------------------------------------------------------
    // Section C: Actionable Alert / Posture Footer Strip
    // ------------------------------------------------------------------
    const attentionUsers = users
      .filter((u) => isBlockedUser(u) || u.overCap || (isNum(userCapPct(u, policy)) && userCapPct(u, policy) >= 80))
      .sort((a, b) => (isBlockedUser(b) ? 1 : 0) - (isBlockedUser(a) ? 1 : 0) || (Number(b.estimatedCost || 0) - Number(a.estimatedCost || 0)));
    const attentionProjects = projects.filter((p) => p.paused || p.state === 'warning');

    let footerEl;
    if (attentionUsers.length || attentionProjects.length) {
      const chips = [];
      attentionProjects.slice(0, 3).forEach((p) => {
        chips.push(h('button', {
          type: 'button',
          class: ['ov-gov-chip', p.paused ? 'danger' : 'warning'],
          onclick: nav('#/antigravity'),
        },
          h('span', { class: 'ov-chip-dot' }),
          h('span', { class: 'truncate' }, p.projectId),
          h('span', { class: 'fw-600 tabular' }, p.paused ? t('Paused') : `${Math.round(p.utilizationPct || 0)}%`)));
      });
      attentionUsers.slice(0, 4).forEach((u) => {
        const blocked = isBlockedUser(u);
        const pct = userCapPct(u, policy);
        chips.push(h('button', {
          type: 'button',
          class: ['ov-gov-chip', blocked ? 'danger' : 'warning'],
          onclick: () => u.uid && openUserDrawer(u.uid, { email: u.email, scope: 'antigravity', onChanged: () => ctx.rerender() }),
        },
          h('span', { class: 'ov-chip-dot' }),
          h('span', { class: 'truncate' }, u.email),
          isNum(pct) ? h('span', { class: 'fw-600 tabular' }, `${Math.round(pct)}%`) : null,
          isNum(u.estimatedCost) ? h('span', { class: 'cell-sub tabular' }, fmt.currency(u.estimatedCost, ccy)) : null));
      });
      footerEl = h('div', { class: 'ov-gov-alerts' },
        h('span', { class: 'ov-gov-alerts-label' }, t('Attention needed')),
        h('div', { class: 'ov-gov-chips' }, chips));
    } else {
      const topUser = [...users].sort((a, b) => (Number(b.estimatedCost || 0) - Number(a.estimatedCost || 0)) || (Number(b.tokens || 0) - Number(a.tokens || 0)))[0];
      const topPct = topUser ? userCapPct(topUser, policy) : null;
      footerEl = h('div', { class: 'ov-gov-ok-foot' },
        h('div', { class: 'row wrap' },
          badge(t('No blocked users'), 'success', { dot: true, size: 'sm' }),
          badge(t('All projects active'), 'success', { dot: true, size: 'sm' })),
        topUser && (Number(topUser.estimatedCost || 0) > 0 || Number(topUser.tokens || 0) > 0)
          ? h('button', {
              type: 'button',
              class: 'ov-top-user-btn',
              onclick: () => topUser.uid && openUserDrawer(topUser.uid, { email: topUser.email, scope: 'antigravity', onChanged: () => ctx.rerender() }),
            },
              h('span', { class: 'cell-sub' }, t('Top current-period user')),
              h('span', { class: 'fw-600 truncate' }, topUser.email),
              h('span', { class: 'tabular' }, `${fmt.currency(topUser.estimatedCost || 0, ccy)}${isNum(topPct) ? ` (${Math.round(topPct)}%)` : ''}`))
          : h('span', { class: 'cell-sub' }, t('All users within cap')));
    }

    mount(bodyHost, kpiStrip, explorerHost, footerEl);
  }, {
    skeletonKind: 'chart',
    signal: ctx.signal,
  });

  return c;
}
