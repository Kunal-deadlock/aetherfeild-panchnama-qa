/* AetherField dashboard.
 * Local static UI. Reads geometry from the LOCAL claims GeoJSON only (never
 * from a scoring API response). Calls /score/batch for scores (no geometry).
 * Flags only — never approve/reject. Data is SYNTHETIC / OFFLINE SAMPLE. */
(function () {
  'use strict';

  var I18N = window.I18N;
  var PRIO_RANK = { high: 0, medium: 1, low: 2 };
  var FILTER_KEYS = ['taluka', 'village', 'season', 'crop', 'confidence'];

  var state = {
    lang: localStorage.getItem('aetherfield_lang') === 'mr' ? 'mr' : 'en',
    records: [],
    filtered: [],
    queueTab: 'SCORED',
    selectedId: null,
    map: null,
    markerLayer: null,
    fitted: false
  };

  function $(id) { return document.getElementById(id); }

  function t(key) {
    var dict = I18N.strings[state.lang] || I18N.strings.en;
    if (dict[key] !== undefined) return dict[key];
    var en = I18N.strings.en[key];
    return en !== undefined ? en : key;
  }

  function esc(v) {
    return String(v === null || v === undefined ? '' : v)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function seasonLabel(s) {
    var k = 'season_' + s;
    return (I18N.strings.en[k] !== undefined) ? t(k) : s;
  }
  function priorityLabel(p) { return t('prio_' + p) || p; }
  function confLabel(c) { return t('conf_' + c) || c; }
  function typeLabel(x) { return t('type_' + x) || x; }
  function indicatorLabel(name) { return t('ind_' + name) || name; }

  function reasonLabel(rc) {
    var fallback = I18N.reasons[rc.code] || {};
    if (state.lang === 'mr') return rc.label_mr || fallback.mr || rc.code;
    return rc.label_en || fallback.en || rc.code;
  }

  function translateNote(note) {
    if (!note) return '';
    return note.split('; ').map(function (part) {
      var tr = I18N.notes[part];
      return (state.lang === 'mr' && tr && tr.mr) ? tr.mr : part;
    }).join('; ');
  }

  function fmt(v, digits) {
    if (v === null || v === undefined) return '—';
    var n = Number(v);
    if (!isFinite(n)) return String(v);
    return n.toFixed(digits === undefined ? 2 : digits);
  }

  function fmtPct(v) {
    if (v === null || v === undefined) return t('na');
    return fmt(v, 1);
  }

  function gap(rec) {
    var esi = rec.result.evidence_stress_index;
    if (esi === null || esi === undefined) return null;
    return esi - rec.claim.claimed_loss_pct;
  }

  function ndviProv(res) {
    var ind = (res.indicators || []).filter(function (i) { return i.name === 'ndvi_anomaly'; })[0];
    return (ind && ind.provenance) || {};
  }

  function sceneDate(res) {
    var p = ndviProv(res);
    return p.ndvi_scene_date || p.acquisition_date || '—';
  }

  function noEvidenceKind(res) {
    if (res.no_evidence_reason) return res.no_evidence_reason;
    var codes = (res.reason_codes || []).map(function (rc) { return rc.code; });
    return codes.indexOf('CROP_NOT_DETECTED') !== -1 ? 'LOW_VEGETATION' : 'CLOUD_OR_INSUFFICIENT_EVIDENCE';
  }

  function noEvidenceSubreason(res) {
    if ((res.queue || (res.evidence_status ? 'NO_EVIDENCE' : 'SCORED')) !== 'NO_EVIDENCE') return '—';
    return t(noEvidenceKind(res) === 'LOW_VEGETATION' ? 'queue_low_veg' : 'queue_cloud_insufficient');
  }

  function sceneAge(res) {
    var d = res.ndvi_scene_age_days;
    return (d === null || d === undefined) ? '—' : String(d) + ' d';
  }

  function status(msg, isInfo) {
    var el = $('status');
    if (!msg) { el.hidden = true; return; }
    el.hidden = false;
    el.textContent = msg;
    el.className = 'status' + (isInfo ? ' info' : '');
  }

  /* ---------------------------------------------------------------- data */

  function loadData() {
    return fetch('/local-data/SYNTHETIC_claims.geojson')
      .then(function (r) { if (!r.ok) throw new Error('geojson'); return r.json(); })
      .then(function (geo) {
        var claims = geo.features.map(function (f) {
          var p = f.properties || {};
          return {
            claim_id: p.claim_id,
            plot_id: p.plot_id,
            geometry: f.geometry,
            crop: p.crop,
            season: p.season,
            claimed_loss_pct: Number(p.claimed_loss_pct),
            taluka: p.taluka,
            village: p.village,
            district: p.district,
            claim_date: p.claim_date
          };
        });
        return fetch('/score/batch', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ claims: claims })
        }).then(function (r) {
          if (!r.ok) throw new Error('score');
          return r.json();
        }).then(function (batch) {
          var byId = {};
          batch.results.forEach(function (res) { byId[res.claim_id] = res; });
          var claimById = {};
          claims.forEach(function (c) { claimById[c.claim_id] = c; });
          state.records = geo.features.map(function (f) {
            var id = f.properties.claim_id;
            return { claim: claimById[id], result: byId[id], geometry: f.geometry };
          }).filter(function (rec) { return rec.claim && rec.result; });
        });
      });
  }

  /* ------------------------------------------------------------- filters */

  function optionValues(key) {
    var vals = {};
    state.records.forEach(function (rec) {
      var v = key === 'confidence' ? rec.result.confidence : rec.claim[key];
      if (v !== undefined && v !== null && v !== '') vals[v] = true;
    });
    return Object.keys(vals).sort();
  }

  function populateFilters() {
    FILTER_KEYS.forEach(function (key) {
      var sel = $('f-' + key);
      sel.innerHTML = '';
      var all = document.createElement('option');
      all.value = '';
      all.textContent = t('f_all');
      sel.appendChild(all);
      optionValues(key).forEach(function (v) {
        var opt = document.createElement('option');
        opt.value = v;
        if (key === 'season') opt.textContent = seasonLabel(v);
        else if (key === 'confidence') opt.textContent = confLabel(v);
        else opt.textContent = v;
        sel.appendChild(opt);
      });
    });
  }

  function sortRecords(list) {
    list.sort(function (a, b) {
      return (Number(b.result.flagged) - Number(a.result.flagged)) ||
        (PRIO_RANK[a.result.review_priority] - PRIO_RANK[b.result.review_priority]) ||
        (Math.abs(gap(b) || 0) - Math.abs(gap(a) || 0)) ||
        ((b.result.evidence_stress_index || 0) - (a.result.evidence_stress_index || 0)) ||
        String(a.claim.claim_id).localeCompare(String(b.claim.claim_id));
    });
  }

  function applyFilters() {
    var taluka = $('f-taluka').value;
    var village = $('f-village').value;
    var season = $('f-season').value;
    var crop = $('f-crop').value;
    var conf = $('f-confidence').value;
    var flaggedOnly = $('f-flagged').checked;

    state.filtered = state.records.filter(function (rec) {
      return (!taluka || rec.claim.taluka === taluka) &&
        (!village || rec.claim.village === village) &&
        (!season || rec.claim.season === season) &&
        (!crop || rec.claim.crop === crop) &&
        (!conf || rec.result.confidence === conf) &&
        (!flaggedOnly || rec.result.flagged);
    });
    sortRecords(state.filtered);
    renderQueue();
    renderMap();
    renderCount();
  }

  function renderCount() {
    $('count').textContent = t('filtered_count')
      .replace('{n}', String(state.filtered.length))
      .replace('{m}', String(state.records.length));
  }

  /* --------------------------------------------------------------- queue */

  function badge(text, cls) {
    return '<span class="badge ' + cls + '">' + esc(text) + '</span>';
  }

  function renderQueue() {
    var body = $('queue-body');
    body.innerHTML = '';
    var rows = state.filtered.filter(function (rec) {
      var q = rec.result.queue || (rec.result.evidence_status ? 'NO_EVIDENCE' : 'SCORED');
      return q === state.queueTab;
    });
    if (state.queueTab === 'NO_EVIDENCE') {
      // Low vegetation (CROP_NOT_DETECTED) rows are shown first for inspection.
      rows = rows.slice().sort(function (a, b) {
        var ra = noEvidenceKind(a.result) === 'LOW_VEGETATION' ? 0 : 1;
        var rb = noEvidenceKind(b.result) === 'LOW_VEGETATION' ? 0 : 1;
        return (ra - rb) || String(a.claim.claim_id).localeCompare(String(b.claim.claim_id));
      });
    }
    if (!rows.length) {
      var empty = document.createElement('tr');
      empty.innerHTML = '<td colspan="13">' + esc(t('no_rows')) + '</td>';
      body.appendChild(empty);
      return;
    }
    rows.forEach(function (rec, index) {
      var res = rec.result;
      var claim = rec.claim;
      var tr = document.createElement('tr');
      if (res.flagged) tr.className = 'flagged-row';
      if (rec.claim.claim_id === state.selectedId) tr.className += ' selected';
      tr.tabIndex = 0;
      tr.setAttribute('aria-label', claim.claim_id + ' — ' + priorityLabel(res.review_priority));
      tr.setAttribute('aria-selected', rec.claim.claim_id === state.selectedId ? 'true' : 'false');
      var rank = state.queueTab === 'SCORED' ? (index + 1) : '—';
      tr.innerHTML =
        '<td>' + esc(rank) + '</td>' +
        '<td class="mono">' + esc(claim.claim_id) + '</td>' +
        '<td>' + esc(noEvidenceSubreason(res)) + '</td>' +
        '<td>' + esc(sceneDate(res)) + '</td>' +
        '<td>' + esc(sceneAge(res)) + '</td>' +
        '<td>' + esc(claim.crop) + ' / ' + esc(seasonLabel(claim.season)) + '</td>' +
        '<td>' + esc(claim.village) + '</td>' +
        '<td>' + esc(fmt(claim.claimed_loss_pct, 1)) + '</td>' +
        '<td>' + esc(fmt(res.evidence_stress_index, 0)) + '</td>' +
        '<td>' + esc(fmtPct(res.peer_percentile)) + '</td>' +
        '<td>' + badge(confLabel(res.confidence), res.confidence) + '</td>' +
        '<td>' + badge(priorityLabel(res.review_priority), res.review_priority) + '</td>' +
        '<td>' + badge(res.flagged ? t('yes') : t('no'), res.flagged ? 'yes' : 'no') + '</td>';
      tr.addEventListener('click', function () { selectClaim(claim.claim_id); });
      tr.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          selectClaim(claim.claim_id);
        }
      });
      body.appendChild(tr);
    });
  }

  /* ----------------------------------------------------------------- map */

  function markerColor(result) {
    if (!result.flagged) return '#64748b';
    return result.review_priority === 'high' ? '#b91c1c' : '#c2410c';
  }

  function initMap() {
    state.map = L.map('map', { zoomControl: true, attributionControl: false });
    state.map.setView([19.0, 75.0], 8);
    state.markerLayer = L.layerGroup().addTo(state.map);
  }

  function renderMap() {
    if (!state.map) initMap();
    state.markerLayer.clearLayers();
    var allBounds = L.latLngBounds([]);
    state.filtered.forEach(function (rec) {
      var res = rec.result;
      var claim = rec.claim;
      var color = markerColor(res);
      var layer = L.geoJSON(
        { type: 'Feature', geometry: rec.geometry, properties: {} },
        {
          style: function () { return { color: color, weight: 2, fillColor: color, fillOpacity: 0.3 }; },
          pointToLayer: function (feature, latlng) {
            return L.circleMarker(latlng, { radius: 8, color: color, weight: 2, fillColor: color, fillOpacity: 0.85 });
          }
        }
      );
      layer.bindPopup(
        '<b>' + esc(claim.claim_id) + '</b><br>' +
        esc(priorityLabel(res.review_priority)) + ' · ESI ' + esc(res.evidence_stress_index) +
        ' · ' + esc(confLabel(res.confidence)) + '<br>' +
        esc(claim.crop) + ' / ' + esc(seasonLabel(claim.season)) + ' · ' + esc(claim.village)
      );
      layer.on('click', function () { selectClaim(claim.claim_id); });
      layer.addTo(state.markerLayer);
      var b = layer.getBounds();
      if (b && b.isValid()) allBounds.extend(b);
    });
    if (allBounds.isValid() && !state.fitted) {
      state.map.fitBounds(allBounds, { padding: [24, 24], maxZoom: 12 });
      state.fitted = true;
    }
  }

  /* -------------------------------------------------------------- detail */

  function findRecord(id) {
    for (var i = 0; i < state.records.length; i++) {
      if (state.records[i].claim.claim_id === id) return state.records[i];
    }
    return null;
  }

  function selectClaim(id) {
    state.selectedId = id;
    renderQueue();
    renderDetail();
  }

  function renderDetail() {
    var box = $('detail');
    var rec = state.selectedId ? findRecord(state.selectedId) : null;
    if (!rec) {
      box.innerHTML = '<p class="hint">' + esc(t('d_select')) + '</p>';
      return;
    }
    var claim = rec.claim;
    var res = rec.result;

    var reasonHtml = res.reason_codes.map(function (rc) {
      var alertCls = ['CLAIM_OVERSTATES', 'CLAIM_UNDERSTATES', 'CROP_NOT_DETECTED', 'INSUFFICIENT_EVIDENCE'].indexOf(rc.code) !== -1 ? ' alert' : '';
      return '<span class="chip' + alertCls + '" title="' + esc(rc.code) + '">' + esc(reasonLabel(rc)) + '</span>';
    }).join('') || '—';

    var rows = [
      [t('d_claim'), claim.claim_id],
      [t('d_plot'), claim.plot_id],
      [t('d_crop'), claim.crop],
      [t('d_season'), seasonLabel(claim.season)],
      [t('d_taluka'), claim.taluka],
      [t('d_village'), claim.village],
      [t('d_district'), claim.district],
      [t('d_date'), claim.claim_date],
      [t('d_queue'), t((res.queue === 'NO_EVIDENCE') ? 'queue_no_evidence_label' : 'queue_scored_label')],
      [t('d_scene_date'), sceneDate(res)],
      [t('d_scene_age'), sceneAge(res)],
      [t('d_claimed'), fmt(claim.claimed_loss_pct, 1)],
      [t('d_esi'), fmt(res.evidence_stress_index, 0)],
      [t('d_gap'), gap(rec) === null ? '—' : (gap(rec) > 0 ? '+' : '') + fmt(gap(rec), 1)],
      [t('d_peer'), fmtPct(res.peer_percentile)],
      [t('d_flag'), res.flagged ? t('yes') : t('no')],
      [t('d_conf'), confLabel(res.confidence)],
      [t('d_priority'), priorityLabel(res.review_priority)]
    ];
    var detailsHtml = rows.map(function (r) {
      return '<div><dt>' + esc(r[0]) + '</dt><dd>' + esc(r[1]) + '</dd></div>';
    }).join('');

    var indHtml = res.indicators.map(function (ind) {
      return '<tr>' +
        '<td>' + esc(indicatorLabel(ind.name)) + '</td>' +
        '<td>' + esc(typeLabel(ind.type)) + '</td>' +
        '<td>' + esc(fmt(ind.stress, 3)) + '</td>' +
        '<td>' + esc(fmt(ind.value, 3)) + '</td>' +
        '<td>' + esc(fmt(ind.baseline, 3)) + '</td>' +
        '<td>' + esc(fmt(ind.anomaly, 3)) + '</td>' +
        '<td>' + esc(ind.quality) + '</td>' +
        '<td>' + esc(ind.note || '') + '<div class="prov mono">' + esc(JSON.stringify(ind.provenance)) + '</div></td>' +
        '</tr>';
    }).join('');

    var noteText = translateNote(res.data_quality_note) || '—';

    box.innerHTML =
      '<dl class="detail-grid">' + detailsHtml + '</dl>' +
      '<div class="detail-section"><h3>' + esc(t('d_reasons')) + '</h3>' + reasonHtml + '</div>' +
      '<div class="detail-section"><h3>' + esc(t('d_note')) + '</h3>' +
      '<div class="note-box">' + esc(noteText) + '</div></div>' +
      '<div class="detail-section"><h3>' + esc(t('d_indicators')) + '</h3>' +
      '<div class="table-wrap"><table class="ind"><thead><tr>' +
      '<th>' + esc(t('ind_name')) + '</th><th>' + esc(t('ind_type')) + '</th>' +
      '<th>' + esc(t('ind_stress')) + '</th><th>' + esc(t('ind_value')) + '</th>' +
      '<th>' + esc(t('ind_base')) + '</th><th>' + esc(t('ind_anom')) + '</th>' +
      '<th>' + esc(t('ind_quality')) + '</th><th>' + esc(t('ind_prov')) + ' / ' + esc(t('ind_note')) + '</th>' +
      '</tr></thead><tbody>' + indHtml + '</tbody></table></div></div>' +
      '<div class="geo-note">' + esc(t('d_geo')) + '</div>';
  }

  /* ----------------------------------------------------------- CSV export */

  var NUMERIC_COLS = {
    claimed_loss_pct: true, evidence_stress_index: true, gap: true, peer_percentile: true, flagged: true
  };

  function csvCell(col, v) {
    var s = String(v === null || v === undefined ? '' : v);
    // Spreadsheet formula-injection guard for text fields only.
    if (!NUMERIC_COLS[col] && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
    return '"' + s.replace(/"/g, '""') + '"';
  }

  function exportCsv() {
    var cols = [
      'claim_id', 'plot_id', 'crop', 'season', 'taluka', 'village', 'district',
      'claim_date', 'queue', 'scene_date', 'scene_age_days', 'claimed_loss_pct',
      'evidence_stress_index', 'gap', 'peer_percentile', 'confidence',
      'review_priority', 'flagged',
      'reason_codes', 'reason_codes_en', 'reason_codes_mr', 'data_quality_note', 'data_label'
    ];
    var lines = [cols.join(',')];
    state.filtered.forEach(function (rec) {
      var claim = rec.claim;
      var res = rec.result;
      var row = {
        claim_id: claim.claim_id,
        plot_id: claim.plot_id,
        crop: claim.crop,
        season: claim.season,
        taluka: claim.taluka,
        village: claim.village,
        district: claim.district,
        claim_date: claim.claim_date,
        queue: res.queue || (res.evidence_status ? 'NO_EVIDENCE' : 'SCORED'),
        scene_date: sceneDate(res),
        scene_age_days: res.ndvi_scene_age_days,
        claimed_loss_pct: claim.claimed_loss_pct,
        evidence_stress_index: res.evidence_stress_index,
        gap: gap(rec) === null ? null : Math.round(gap(rec) * 100) / 100,
        peer_percentile: (res.peer_percentile === null || res.peer_percentile === undefined)
          ? null : Math.round(res.peer_percentile * 100) / 100,
        confidence: res.confidence,
        review_priority: res.review_priority,
        flagged: res.flagged,
        reason_codes: res.reason_codes.map(function (r) { return r.code; }).join('|'),
        reason_codes_en: res.reason_codes.map(function (r) { return r.label_en; }).join('|'),
        reason_codes_mr: res.reason_codes.map(function (r) { return r.label_mr; }).join('|'),
        data_quality_note: res.data_quality_note || '',
        data_label: 'SYNTHETIC / OFFLINE SAMPLE'
      };
      lines.push(cols.map(function (c) { return csvCell(c, row[c]); }).join(','));
    });
    var blob = new Blob(['\ufeff' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'SYNTHETIC_review_queue.csv';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  /* ----------------------------------------------------------- language */

  function applyLanguage() {
    document.documentElement.lang = state.lang === 'mr' ? 'mr' : 'en';
    $('lang-en').className = state.lang === 'en' ? 'active' : '';
    $('lang-mr').className = state.lang === 'mr' ? 'active' : '';
    var nodes = document.querySelectorAll('[data-i18n]');
    for (var i = 0; i < nodes.length; i++) {
      var key = nodes[i].getAttribute('data-i18n');
      var text = t(key);
      if (text !== key) nodes[i].textContent = text;
    }
    if (state.records.length) {
      var keep = {};
      FILTER_KEYS.forEach(function (k) { keep[k] = $('f-' + k).value; });
      populateFilters();
      FILTER_KEYS.forEach(function (k) { $('f-' + k).value = keep[k]; });
      applyFilters();
      renderDetail();
    }
  }

  function setLanguage(lang) {
    state.lang = lang;
    localStorage.setItem('aetherfield_lang', lang);
    applyLanguage();
  }

  /* --------------------------------------------------------------- init */

  function setQueueTab(tab) {
    state.queueTab = tab;
    $('tab-scored').className = tab === 'SCORED' ? 'active' : '';
    $('tab-no-evidence').className = tab === 'NO_EVIDENCE' ? 'active' : '';
    $('tab-scored').setAttribute('aria-selected', tab === 'SCORED' ? 'true' : 'false');
    $('tab-no-evidence').setAttribute('aria-selected', tab === 'NO_EVIDENCE' ? 'true' : 'false');
    renderQueue();
  }

  function init() {
    $('lang-en').addEventListener('click', function () { setLanguage('en'); });
    $('lang-mr').addEventListener('click', function () { setLanguage('mr'); });
    $('tab-scored').addEventListener('click', function () { setQueueTab('SCORED'); });
    $('tab-no-evidence').addEventListener('click', function () { setQueueTab('NO_EVIDENCE'); });
    $('export-csv').addEventListener('click', exportCsv);
    FILTER_KEYS.forEach(function (k) { $('f-' + k).addEventListener('change', applyFilters); });
    $('f-flagged').addEventListener('change', applyFilters);
    applyLanguage();
    status(t('loading'), true);
    loadData().then(function () {
      status('');
      populateFilters();
      applyFilters();
      renderDetail();
    }).catch(function () {
      status(t('error_load'), false);
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
