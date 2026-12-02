    const bidderPanel = (() => {
      const panel = document.querySelector('[data-bidder]');
      const get = name => panel.querySelector('[data-bidder-' + name + ']');
      const origin = '/v1/sheet-vitrina-v1/ads/bidder';
      const number = new Intl.NumberFormat('ru-RU', {maximumFractionDigits: 1});
      const pct = (v, total) => total > 0 ? number.format(100 * v / total) + '%' : '—';
      const formatDate = ms => new Intl.DateTimeFormat('ru-RU', {timeZone:'Europe/Moscow'}).format(ms);
      const labels = {queued:'В очереди', running:'Замер выполняется', complete:'Замер завершён',
        partial:'Частичный результат', interrupted:'Замер прерван', failed:'Замер завершён с ошибкой'};
      const basis = {search_impressions_with_known_position:'Показы с известной позицией',
        fullstats_search_direct_impressions:'Все поисковые показы'};
      let points = [], selected = new Set(), run = null, online = false, submitting = false, touched = false;
      let timer, generation = 0, pending = null, verifyingId = null, restoredId = false;
      const expanded = new Set();
      function element(tag, text, cls) {
        const out = document.createElement(tag);
        if (text !== undefined) out.textContent = text;
        if (cls) out.className = cls;
        return out;
      }
      function visible() { return !panel.hidden && !!panel.getClientRects().length && !document.hidden; }
      function busy() { return !!run && ['queued','running'].includes(run.state); }
      async function api(path, post) {
        const options = {cache:'no-store', credentials:'same-origin', signal:AbortSignal.timeout(10000)};
        if (post) Object.assign(options, {method:'POST', headers:{'Content-Type':'application/json','X-WB-Bidder':'1'},body:JSON.stringify(post)});
        const res = await fetch(origin + path, options);
        const body = await res.json();
        if (!res.ok) {const e = new Error(body.error || 'Bidder временно недоступен'); e.status = res.status; throw e;}
        return body;
      }
      function controls() {
        get('count').textContent = selected.size;
        const all = get('all');
        all.disabled = !points.length;
        all.checked = !!points.length && selected.size === points.length;
        all.indeterminate = selected.size > 0 && selected.size < points.length;
        const starting = submitting || verifyingId !== null;
        get('start').disabled = starting || busy() || !online || !selected.size || !get('coverage').checkValidity();
        const progress = get('progress');
        progress.hidden = !starting && !busy();
        if (!starting && busy() && run.total && run.done > 0) {progress.max = run.total; progress.value = run.done;}
        else progress.removeAttribute('value');
      }
      function options() {
        const box = get('options'); box.replaceChildren();
        const groups = new Map();
        points.forEach(p => {
          if (!groups.has(p.wb_region)) {
            const group = element('fieldset');
            group.append(element('legend', p.region_name));
            box.append(group); groups.set(p.wb_region, group);
          }
          const label = element('label'), input = element('input'), info = element('span', p.city + ' · ' + p.short);
          input.type = 'checkbox'; input.checked = selected.has(p.key);
          info.append(element('small', p.address + (p.rating ? ' · ★ ' + number.format(p.rating) + ' (' + (p.rating_source || 'карты') + ')' : '')));
          label.append(input, info); groups.get(p.wb_region).append(label);
          input.addEventListener('change', () => {
            touched = true;
            if (input.checked) selected.add(p.key); else selected.delete(p.key);
            controls(); table();
          });
        });
      }
      function table() {
        const box = get('table'); box.replaceChildren();
        const pp = points.filter(p => selected.has(p.key));
        if (run && !touched) {
          const retired = run.settings.pickups.filter(saved => !points.some(p => p.key === saved.key));
          pp.push(...retired.map(p => ({...p, wb_region:'archived', region_short:'Прошлый замер',
            region_name:'ПВЗ из прежнего справочника'})));
        }
        if (!pp.length) return;
        function headers(t, labels) {
          const head = t.createTHead(), regions = head.insertRow(), places = head.insertRow();
          labels.forEach(text => {
            const h = element('th', text); h.rowSpan = 2; h.scope = 'col'; regions.append(h);
          });
          // The active catalogue is in report order. Retired points from a saved run are last.
          let previous = null, group;
          pp.forEach(p => {
            const region = p.wb_region || 'archived';
            if (region !== previous) {
              group = element('th', p.region_short || 'Прошлый замер');
              group.scope = 'colgroup'; group.title = p.region_name || 'ПВЗ из прежнего справочника';
              regions.append(group); previous = region;
            } else group.colSpan += 1;
            const h = element('th', p.short); h.scope = 'col'; h.title = p.address;
            h.append(element('small', p.city)); places.append(h);
          });
        }
        const t = element('table');
        headers(t, ['Карточка WB', 'Кластеры', 'Охват отбора']);
        const body = t.createTBody();
        box.append(t);
        const cards = run?.result?.cards;
        if (!cards) {
          const td = body.insertRow().insertCell(); td.colSpan = 3 + pp.length;
          td.textContent = busy() ? 'Собираем данные…' : 'Запустите замер для выбранных ПВЗ'; return;
        }
        cards.forEach(c => {
          const row = body.insertRow(), identity = row.insertCell(), button = element('button',
            (expanded.has(c.nm) ? '▾ ' : '▸ ') + c.name, 'bidder-link');
          button.type = 'button'; button.setAttribute('aria-expanded', String(expanded.has(c.nm)));
          button.onclick = () => {if (expanded.has(c.nm)) expanded.delete(c.nm); else expanded.add(c.nm); table();};
          identity.append(button, element('small', String(c.nm)));
          const chosen = c.clusters.filter(k => k.selected).length;
          row.insertCell().textContent = chosen + ' / ' + c.clusters.length;
          const coverage = row.insertCell();
          coverage.append(element('strong',pct(c.selected_views,c.total)),element('small',basis[c.basis] || 'Нет статистики'));
          if (c.total && c.selected_views * 100 < run.settings.coverage * c.total)
            coverage.append(element('small','Все доступные кластеры'));
          pp.forEach(p => {
            const cell = row.insertCell(), entry = run.result.points[p.key], sum = entry?.summary?.[String(c.nm)];
            if (c.error || !c.total) {cell.textContent = c.error ? 'Нет статистики' : 'Нет показов'; return;}
            if (!sum) {cell.textContent = !run.settings.pickups.some(x=>x.key===p.key) ? 'Нужен замер' : (busy() ? 'В работе' : 'Нет замера'); return;}
            cell.append(element('strong',sum.mean == null ? '—' : number.format(sum.mean) + ' место'),
              element('small',sum.range ? 'Места ' + sum.range.join('–') + ' · найдено ' + sum.found + '/' + chosen : 'Нет точной позиции'),
              element('small','Измерено ' + pct(sum.scanned_weight,c.total) + ' · в среднем ' + pct(sum.found_weight,c.total)));
            if (entry.error) cell.append(element('small',entry.error));
          });
          if (!expanded.has(c.nm)) return;
          const detail = body.insertRow().insertCell(); detail.colSpan = 3 + pp.length; detail.className = 'bidder-detail';
          detail.append(element('strong','Кампания ' + c.campaign + ' · ' + (c.total == null ? 'показы недоступны' : number.format(c.total) + ' показов')));
          const dt=element('table');
          headers(dt, ['Поисковый кластер','Показы','Вес']);
          const db=dt.createTBody();
          c.clusters.forEach(k => {
            const tr=db.insertRow(); tr.append(element('th',k.phrase)); tr.insertCell().textContent=number.format(k.weight);
            tr.insertCell().textContent=pct(k.weight,c.total);
            pp.forEach(p=>{
              const obs=run.result.points[p.key]?.observations?.[k.phrase], cell=tr.insertCell();
              cell.textContent=!k.selected ? 'Вне отбора' : obs?.state==='ok' ? String(obs.ranks[String(c.nm)] ?? 'За топ-' + run.result.depth) : obs?.error || 'Нет замера';
              if (obs?.at) cell.title = new Date(obs.at).toLocaleString('ru-RU');
            });
          });
          detail.append(dt);
        });
      }
      function show(state) {
        online = state.online; run = state.run;
        if (!touched && run && !restoredId) {
          const stored = new Set(run.settings.pickups.map(p=>p.key));
          selected = new Set(points.filter(p=>stored.has(p.key)).map(p=>p.key));
          get('coverage').value = run.settings.coverage; restoredId = true; options();
        }
        const end = run ? Date.parse(run.day + 'T12:00:00Z') : null;
        get('period').textContent = run ? 'Веса за ' + formatDate(end - 13*86400000) + ' – ' + formatDate(end) +
          ' · цель ' + run.settings.coverage + '% · запуск ' + new Date(run.created*1000).toLocaleString('ru-RU') + (run.finished ? ' · ' + Math.round(run.finished - run.created) + ' с' : '') : '';
        let status = run ? (run.message || labels[run.state]) : (online ? 'Готов к ручному запуску' : 'Исполнитель Bidder не подключён');
        if (run?.total) {
          status += ' · Измерено ' + run.measured + ' из ' + run.total + ' · Пропущено ' + run.skipped;
          if (run.errors) status += ' · С ошибкой ' + run.errors;
        }
        get('status').textContent = status;
        controls(); table();
      }
      async function refresh(token) {
        if (submitting || panel.hidden || token !== generation) return;
        try {
          if (!points.length) {
            const data = await api('/pickups');
            if (token !== generation) return;
            points=data.pickups; if (points.length) selected.add(points[0].key); options(); table();
          }
          const state = await api(verifyingId ? '/runs/' + verifyingId : '/latest');
          if (token !== generation) return;
          if (verifyingId) {verifyingId=null; pending=null;}
          show(state);
        } catch(e) {
          if (token !== generation) return;
          if (verifyingId && e.status === 404) {
            verifyingId=null; online=true;
            get('status').textContent='Запуск не найден. Можно повторить замер.';
          } else {
            online=false;
            get('status').textContent=verifyingId ? 'Проверяем, принят ли замер…' : e.message;
          }
          controls();
        }
        if (token === generation && visible() && (busy() || !online))
          timer = setTimeout(()=>refresh(token),online ? 1800 : 6000);
      }
      get('start').onclick = async () => {
        if (submitting || verifyingId || busy() || !get('coverage').checkValidity()) return;
        const args={coverage:Number(get('coverage').value),pickups:[...selected].sort()};
        if (!pending || JSON.stringify(args)!==JSON.stringify(pending.args)) pending={args,id:crypto.randomUUID()};
        submitting=true; clearTimeout(timer); ++generation; controls();
        get('status').textContent='Запускаем замер…';
        try {
          const state=await api('/runs',{id:pending.id,...args}); pending=null;
          if (!panel.hidden) show(state);
        } catch(e) {
          if (e.status && e.status < 500) pending=null;
          else verifyingId=pending.id;
          if (!panel.hidden) get('status').textContent=verifyingId ? 'Проверяем, принят ли замер…' : e.message;
        } finally {
          submitting=false; controls();
          const token=generation;
          if (!panel.hidden) timer=setTimeout(()=>refresh(token),1800);
        }
      };
      get('all').onchange = event => {
        touched = true;
        selected = new Set(event.target.checked ? points.map(p => p.key) : []);
        options(); controls(); table();
      };
      get('coverage').oninput = () => {touched=true;controls();};
      document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (visible()) refresh(++generation);
      });
      return {setActive(active) {
        panel.hidden=!active; clearTimeout(timer); const token=++generation;
        if (active) refresh(token);
      }};
    })();
