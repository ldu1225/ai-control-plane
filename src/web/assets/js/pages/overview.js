/**
 * Overview: cross-module governance posture.
 */
import { h, append } from '../core/dom.js';
import { t } from '../core/i18n.js';
import { fmt, isNum, DASH } from '../core/format.js';
import { api } from '../core/api.js';
import { isModuleEnabled } from '../core/state.js';
import { pageHeader, kpi, card, badge, button, dataTable, statusBadge, userCell, emptyState, load } from '../core/components.js';
import { serverText } from '../core/messages.js';
import { lineChart, barChart, donutChart, fromTimeline, TONES, colorAt } from '../core/charts.js';
import { pageFlow, fetchRange, rangeText, deltaOf, chartCard, mountCharts, openUserDrawer, actionCell } from './_shared.js';
import { widgetBoard } from '../core/widgets.js';

export default async function render(ctx) {
  const header = pageHeader({
    title: t('Overview'),
    desc: t('Governance posture across Gemini Enterprise, Gemini Platform, models and cloud spend.'),
    actions: isModuleEnabled('analyst') ? button({ label: t('Ask AI Analyst'), icon: 'spark', onClick: () => ctx.navigate('#/analyst') }) : null,
  });
  return pageFlow(ctx, {
    header,
    kpiCount: 8,
    blocks: 2,
    fetcher: () => fetchRange(ctx, '/api/v1/overview/summary'),
    render: (body, d) => renderOverview(ctx, body, d),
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

function renderOverview(ctx, body, d) {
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
  // Personal widgets: Telemetry Extensions dashboards each person pins here and arranges by drag and drop.
  const board = widgetBoard({ page: 'overview', signal: ctx.signal, navigate: ctx.navigate, prominent: true });
  if (board) body.append(board);

  // Executive live Governance & Model Usage row (Caps, Blocked/Suspended Users, Current Period Model Breakdown)
  if (isModuleEnabled('antigravity')) {
    body.append(governanceControlRow(ctx, nav));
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
  load(healthHost, () => api.get('/api/v1/health', null, { signal: ctx.signal }), (res) => {
    const checks = res.data.checks || [];
    append(healthHost, [h('div', { class: 'checklist' }, checks.map((c) => h('div', { class: 'check-item' },
      statusBadge(c.status, { size: 'sm' }),
      h('div', { class: 'ci-text' }, h('div', null, t(c.label || c.id)), c.detail ? h('div', { class: 'ci-sub' }, serverText(c.detail)) : null))))]);
  }, { skeletonKind: 'lines', signal: ctx.signal });
  return null;
}

function utilMeter(pct) {
  if (!isNum(pct)) return h('span', { class: 'text-muted' }, DASH);
  const clamped = Math.max(0, Math.min(100, pct));
  const tone = pct >= 100 ? 'danger' : (pct >= 80 ? 'warning' : 'ok');
  const fill = h('span', { class: ['ov-meter-fill', tone] });
  fill.style.width = `${clamped}%`;
  return h('div', { class: 'ov-meter' },
    h('span', { class: 'ov-meter-track' }, fill),
    h('span', { class: ['ov-meter-pct', tone, 'tabular'] }, `${Math.round(pct)}%`));
}

function aggregateCurrentModels(users) {
  const map = new Map();
  (Array.isArray(users) ? users : []).forEach((u) => {
    const list = Array.isArray(u && u.byModel) ? u.byModel : (Array.isArray(u && u.models) ? u.models : []);
    list.forEach((m) => {
      const name = String((m && m.model) || '').trim();
      if (!name) return;
      const cur = map.get(name) || { model: name, tokens: 0, requests: 0, cost: 0 };
      cur.tokens += Number(m.tokens || 0);
      cur.requests += Number(m.requests || 0);
      cur.cost += isNum(m.cost) ? Number(m.cost) : 0;
      map.set(name, cur);
    });
  });
  return Array.from(map.values()).sort((a, b) => (b.cost - a.cost) || (b.tokens - a.tokens));
}

function governanceControlRow(ctx, nav) {
  const row = h('div', { class: 'grid' });
  const govHost = h('div');
  const modHost = h('div');

  const govCard = card({
    title: t('Caps & access control'),
    subtitle: t('Live enforcement status, blocked users and cap utilization'),
    actions: button({ label: t('Manage caps'), size: 'xs', variant: 'ghost', iconRight: 'arrow-right', onClick: nav('#/antigravity') }),
    body: govHost,
  });
  govCard.classList.add('span-7');

  const modCard = card({
    title: t('Current period model usage'),
    subtitle: t('Live token volume and estimated cost by model'),
    actions: button({ label: t('Models'), size: 'xs', variant: 'ghost', iconRight: 'arrow-right', onClick: nav('#/models') }),
    body: modHost,
  });
  modCard.classList.add('span-5');

  append(row, [govCard, modCard]);

  load(govHost, () => api.get('/api/v1/governance/antigravity/status', null, { signal: ctx.signal }), (res) => {
    const s = (res && res.data) || {};
    const policy = s.policy || {};
    const totals = s.totals || {};
    const enf = s.enforcement || {};
    const ccy = policy.currency || 'USD';
    const users = Array.isArray(s.users) ? s.users : [];
    const groupsTotal = (s.groupsSummary && isNum(s.groupsSummary.total)) ? s.groupsSummary.total : 0;

    const isBlockedState = (st) => st === 'CAPPED' || st === 'BLOCKED' || st === 'ENFORCEABLE_CAPPED' || st === 'ENFORCEABLE_BLOCKED';
    const blockedCount = isNum(totals.suspended)
      ? totals.suspended + users.filter((u) => u.state === 'BLOCKED' || u.state === 'ENFORCEABLE_BLOCKED').length
      : users.filter((u) => isBlockedState(u.state)).length;
    const reviewCount = isNum(totals.review) ? totals.review : ((s.reviewQueue || []).length);
    const overCapCount = isNum(totals.overCap) ? totals.overCap : users.filter((u) => u.overCap).length;
    const capText = isNum(policy.costCap) && policy.costCap > 0 ? fmt.currency(policy.costCap, ccy) : t('No cost cap');
    const modeLabel = (enf.mode || policy.enforcementMode) === 'auto' ? t('Automatic suspension') : t('Manual review');
    const nextReset = policy.nextReset || (s.period && s.period.resetAt) || null;

    const postureStrip = h('div', { class: 'ov-gov-stats' },
      h('div', { class: ['ov-gov-stat', blockedCount > 0 ? 'danger' : ''] },
        h('span', { class: 'ov-gov-label' }, t('Suspended / blocked')),
        h('span', { class: 'ov-gov-val tabular' }, fmt.int(blockedCount))),
      h('div', { class: ['ov-gov-stat', (overCapCount > 0 || reviewCount > 0) ? 'warning' : ''] },
        h('span', { class: 'ov-gov-label' }, t('Over cap / review')),
        h('span', { class: 'ov-gov-val tabular' }, fmt.int(Math.max(overCapCount, reviewCount)))),
      h('div', { class: 'ov-gov-stat' },
        h('span', { class: 'ov-gov-label' }, t('Policy & mode')),
        h('span', { class: 'ov-gov-val' }, capText),
        h('span', { class: 'ov-gov-sub' }, modeLabel)),
      h('div', { class: 'ov-gov-stat' },
        h('span', { class: 'ov-gov-label' }, t('Groups / next reset')),
        h('span', { class: 'ov-gov-val tabular' }, t('{n} groups', { n: fmt.int(groupsTotal) })),
        nextReset ? h('span', { class: 'ov-gov-sub' }, fmt.dateTime(nextReset)) : null));

    const ranked = [...users].sort((a, b) => {
      const ba = isBlockedState(a.state) ? 2 : (a.overCap ? 1 : 0);
      const bb = isBlockedState(b.state) ? 2 : (b.overCap ? 1 : 0);
      if (bb !== ba) return bb - ba;
      return (Number(b.estimatedCost || 0) - Number(a.estimatedCost || 0)) || (Number(b.tokens || 0) - Number(a.tokens || 0));
    }).slice(0, 5);

    const userTable = ranked.length ? dataTable({
      columns: [
        {
          key: 'email', label: t('User'),
          render: (u) => {
            const sub = (u.groups && u.groups.length) ? u.groups.map((g) => g.name || g.id).slice(0, 2).join(', ') : null;
            return userCell(u.email, sub, { compact: true });
          },
        },
        {
          key: 'estimatedCost', label: t('Usage'), align: 'num',
          render: (u) => h('div', { class: 'cell-stack', style: 'align-items:flex-end' },
            h('span', { class: 'fw-600 tabular' }, isNum(u.estimatedCost) ? fmt.currency(u.estimatedCost, ccy) : DASH),
            h('span', { class: 'cell-sub tabular' }, `${fmt.compact(u.tokens || 0)} · ${fmt.int(u.requests || 0)}`)),
        },
        {
          key: 'utilizationPct', label: t('Cap usage'), align: 'num',
          render: (u) => {
            const pct = isNum(u.utilizationPct) ? u.utilizationPct
              : (isNum(u.capUtilization) ? u.capUtilization * 100
                : (isNum(policy.costCap) && policy.costCap > 0 && isNum(u.estimatedCost) ? (u.estimatedCost / policy.costCap) * 100 : null));
            return utilMeter(pct);
          },
        },
        {
          key: 'state', label: t('Status'),
          render: (u) => {
            const blocked = isBlockedState(u.state);
            const tone = blocked ? 'danger' : (u.overCap ? 'warning' : 'success');
            const lbl = u.state === 'CAPPED' || u.state === 'ENFORCEABLE_CAPPED'
              ? t('Suspended by cap')
              : (u.state === 'BLOCKED' || u.state === 'ENFORCEABLE_BLOCKED' ? t('Blocked') : (u.overCap ? t('Over cap') : t('Allowed')));
            const until = u.suspension && u.suspension.until;
            return h('div', { class: 'cell-stack' },
              badge(lbl, tone, { dot: true, size: 'sm' }),
              blocked && until ? h('span', { class: 'cell-sub' }, t('Restored at {time}', { time: fmt.dateTime(until) })) : null);
          },
        },
      ],
      rows: ranked,
      searchable: false,
      pageSize: 5,
      onRowClick: (u) => u.uid && openUserDrawer(u.uid, { email: u.email, scope: 'antigravity', onChanged: () => ctx.rerender() }),
    }) : emptyState({
      icon: 'shield',
      compact: true,
      title: t('No active cap usage yet'),
      body: t('Users and blocked accounts in the current settlement period will appear here.'),
    });

    append(govHost, [postureStrip, h('div', { class: 'ov-gov-table' }, userTable)]);

    // Populate Right Card: Current Period Model Usage Breakdown
    const models = aggregateCurrentModels(users);
    const totalCost = models.reduce((acc, m) => acc + m.cost, 0);
    const totalToks = models.reduce((acc, m) => acc + m.tokens, 0);
    if (!models.length) {
      append(modHost, [emptyState({
        icon: 'cpu',
        compact: true,
        title: t('No model usage in current period'),
        body: t('Model token and cost breakdown appears here once inference logs arrive.'),
      })]);
    } else {
      const top = models.slice(0, 6);
      const list = h('div', { class: 'ov-model-list' }, top.map((m, idx) => {
        const share = totalCost > 0 ? (m.cost / totalCost) * 100 : (totalToks > 0 ? (m.tokens / totalToks) * 100 : 0);
        const bar = h('span', { class: 'ov-model-bar-fill' });
        bar.style.width = `${Math.max(2, Math.min(100, share))}%`;
        bar.style.background = colorAt(idx);
        return h('div', { class: 'ov-model-item' },
          h('div', { class: 'ov-model-top' },
            h('span', { class: 'cell-mono fw-600 truncate', title: m.model }, m.model),
            h('span', { class: 'ov-model-nums tabular' },
              h('strong', null, fmt.currency(m.cost, ccy)),
              h('span', { class: 'cell-sub' }, ` · ${fmt.compact(m.tokens)} (${Math.round(share)}%)`))),
          h('div', { class: 'ov-model-bar' }, bar));
      }));
      const foot = h('div', { class: 'ov-model-foot' },
        h('span', { class: 'cell-sub' }, t('{n} models active', { n: fmt.int(models.length) })),
        h('span', { class: 'fw-600 tabular' }, `${fmt.compact(totalToks)} · ${fmt.currency(totalCost, ccy)}`));
      append(modHost, [list, foot]);
    }
  }, {
    skeletonKind: 'table',
    signal: ctx.signal,
    onError: () => {
      append(modHost, [emptyState({ icon: 'alert-triangle', tone: 'warning', compact: true, title: t('Data source unavailable') })]);
    },
  });

  return row;
}
