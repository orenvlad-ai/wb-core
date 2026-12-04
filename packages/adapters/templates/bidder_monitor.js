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
      let catalogVersion = null;
      let catalog = [], chosenSkus = new Set(), points = [], selected = new Set(), run = null, online = false, submitting = false, touched = false;
      let timer, generation = 0, pending = null, verifyingId = null, restoredId = false;
      let optionsDirty=true, catalogReady=false, loadedAt=0;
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
        get('sku-count').textContent = chosenSkus.size;
        const skuAll = get('sku-all'), available = catalog.filter(c=>c.available).length;
        skuAll.disabled = !available; skuAll.checked = !!available && chosenSkus.size===available;
        skuAll.indeterminate = chosenSkus.size>0 && chosenSkus.size<available;
        const all = get('all');
        all.disabled = !points.length;
        all.checked = !!points.length && selected.size === points.length;
        all.indeterminate = selected.size > 0 && selected.size < points.length;
        const starting = submitting || verifyingId !== null;
        get('start').disabled = starting || busy() || !online || !catalogReady || !selected.size || !chosenSkus.size || !get('coverage').checkValidity();
        const progress = get('progress');
        progress.hidden = !starting && !busy();
        if (!starting && busy() && run.total && run.done > 0) {progress.max = run.total; progress.value = run.done;}
        else progress.removeAttribute('value');
      }
      function checkbox(text, checked, change) {
        const label = element('label'), input = element('input');
        input.type = 'checkbox'; input.checked = checked;
        input.addEventListener('change', () => change(input.checked));
        label.append(input, document.createTextNode(text));
        return {label, input};
      }
      function group(box, name) {
        const field = element('fieldset'); field.append(element('legend', name)); box.append(field); return field;
      }
      function options() {
        const box = get('options'); box.replaceChildren();
        const groups = new Map();
        points.forEach(p => {
          if (!groups.has(p.wb_region)) groups.set(p.wb_region, group(box,p.region_name));
          const {label} = checkbox(p.city + ' · ' + p.short, selected.has(p.key), checked => {
            touched = true;
            if (checked) selected.add(p.key); else selected.delete(p.key);
            controls(); table();
          });
          label.title = p.address + (p.rating ? ' · ★ ' + number.format(p.rating) : '');
          groups.get(p.wb_region).append(label);
        });
      }
      function skuOptions(restoreFocus) {
        const box = get('sku-options'), search = get('filter').value.trim().toLocaleLowerCase('ru');
        const scroll = box.scrollTop, groups = new Map();
        box.replaceChildren();
        for (const card of catalog) {
          if (![card.name,card.category,card.nm].join(' ').toLocaleLowerCase('ru').includes(search)) continue;
          if (!groups.has(card.category)) groups.set(card.category,[]);
          groups.get(card.category).push(card);
        }
        function change(ids, checked, focus) {
          touched = true;
          for (const id of ids) { if (checked) chosenSkus.add(id); else chosenSkus.delete(id); }
          skuOptions(focus); controls();
        }
        for (const [name,cards] of groups) {
          const field = group(box,name), available = cards.filter(c=>c.available).map(c=>c.nm);
          const checked = available.filter(nm=>chosenSkus.has(nm)).length;
          const heading = checkbox(name, !!available.length && checked===available.length,
            on=>change(available,on,'group-'+name));
          heading.input.indeterminate = checked>0 && checked<available.length;
          heading.input.disabled = !available.length;
          heading.input.dataset.choice = 'group-'+name;
          field.firstChild.replaceChildren(heading.label);
          cards.sort((a,b)=>a.name.localeCompare(b.name,'ru',{numeric:true}) || a.nm-b.nm);
          for (const card of cards) {
            const {label,input} = checkbox(card.name,chosenSkus.has(card.nm),on=>change([card.nm],on,String(card.nm)));
            input.disabled=!card.available; input.dataset.choice=String(card.nm);
            label.append(element('small',card.available ? String(card.nm) : card.reason,'bidder-hint'));
            label.title=card.name+' · '+card.nm+(card.reason?' · '+card.reason:'');
            field.append(label);
          }
        }
        if (!groups.size) box.append(element('small','Карточки не найдены'));
        box.scrollTop=scroll;
        if (restoreFocus) Array.from(box.querySelectorAll('input')).find(el=>el.dataset.choice===restoreFocus)?.focus({preventScroll:true});
      }
      function table() {
        const box=get('table'); box.replaceChildren();
        const pp=points.filter(p=>selected.has(p.key));
        if (run && !touched) {
          pp.push(...run.settings.pickups.filter(saved=>!points.some(p=>p.key===saved.key)).map(p=>({
            ...p,wb_region:'archived',region_short:'Прошлый замер',region_name:'ПВЗ из прежнего справочника'})));
        }
        if (!pp.length) return;
        const pooled=pp.length>1, columns=3+Number(pooled)+pp.length;
        function headers(t, labels) {
          const cols=element('colgroup');
          for (const cls of ['bidder-id-col','bidder-stat-col','bidder-stat-col']) cols.append(element('col',undefined,cls));
          if (pooled) cols.append(element('col',undefined,'bidder-all-col'));
          pp.forEach(()=>cols.append(element('col'))); t.append(cols);
          const head=t.createTHead(), regions=head.insertRow(), places=head.insertRow();
          if (pooled) labels.push('Средний рейтинг');
          labels.forEach(text=>{
            const h=element('th',text);h.rowSpan=2;h.scope='col';regions.append(h);
            if(text==='Средний рейтинг') h.title='Сумма (позиция × показы ключа) / сумма весов подтверждённых позиций по выбранным ПВЗ';
          });
          let prev, region;
          for(const p of pp) {
            if(prev!==p.wb_region) {
              region=element('th',p.region_short);region.scope='colgroup';region.title=p.region_name;
              regions.append(region);prev=p.wb_region;
            } else region.colSpan++;
            const h=element('th',undefined,'bidder-point-head');h.scope='col';h.title=p.address;
            h.append(element('span',p.table_label || p.short));
            const shortCity={'Санкт-Петербург':'СПб','Нижний Новгород':'Н. Новг.','Екатеринбург':'Екб','Ростов-на-Дону':'Ростов','Новосибирск':'Новосиб.'};
            const city=element('small',shortCity[p.city] || p.city);city.title=p.city;h.append(city);places.append(h);
          }
        }
        const t=element('table');headers(t,['Карточка WB','Ключи','Охват']);box.append(t);
        const body=t.createTBody(), cards=run?.result?.cards;
        if (!cards?.length) {
          const cell=body.insertRow().insertCell();cell.colSpan=columns;
          cell.textContent=busy()?'Готовим замер…':'Запустите замер для выбранных карточек и ПВЗ';return;
        }
        const category=c=>c.category || 'Без группы';
        const name=c=>c.name || String(c.nm);
        const categoryRank=new Map();
        catalog.forEach(c=>{if(!categoryRank.has(category(c)))categoryRank.set(category(c),categoryRank.size);});
        const ordered=[...cards].sort((a,b)=>(categoryRank.get(category(a))??Number.MAX_SAFE_INTEGER)-(categoryRank.get(category(b))??Number.MAX_SAFE_INTEGER) ||
          name(a).localeCompare(name(b),'ru',{numeric:true}) || a.nm-b.nm);
        let previous;
        for (const c of ordered) {
          if (previous!==category(c)) {
            const row=body.insertRow();row.className='bidder-category';const h=element('th',category(c));
            h.colSpan=columns;row.append(h);previous=category(c);
          }
          const row=body.insertRow(), identity=row.insertCell();
          const button=element('button',(expanded.has(c.nm)?'▾ ':'▸ ')+name(c),'bidder-link');
          button.type='button';button.setAttribute('aria-expanded',String(expanded.has(c.nm)));
          button.onclick=()=>{if(expanded.has(c.nm)) expanded.delete(c.nm);else expanded.add(c.nm);table();};
          identity.append(button,element('small',String(c.nm)));
          const chosen=c.clusters.filter(k=>k.selected).length;
          row.insertCell().textContent=chosen+' / '+c.clusters.length;
          const coverage=row.insertCell();coverage.textContent=pct(c.selected_views,c.total);
          coverage.title=c.warning || ((basis[c.basis] || 'Нет статистики')+' · '+c.selected_views+' из '+(c.total??'—'));
          if(c.warning || (c.total && c.selected_views*100<run.settings.coverage*c.total))
            coverage.append(element('small','Все ключи'));
          const summaries=pp.map(p=>run.result.points[p.key]?.summary?.[String(c.nm)]);
          if(pooled) {
            const cell=row.insertCell();let weighted=0,weight=0;
            for(const sum of summaries) if(sum){weighted+=sum.weighted_sum || 0;weight+=sum.found_weight;}
            cell.append(element('strong',weight ? number.format(weighted/weight) : '—'),
              element('small',pct(weight,c.selected_views*pp.length)));
            cell.title='Подтверждённые позиции покрывают '+pct(weight,c.selected_views*pp.length)+' веса выбранных ключей и ПВЗ';
          }
          pp.forEach((p,i)=>{
            const cell=row.insertCell(),entry=run.result.points[p.key],sum=summaries[i];
            if(!sum || sum.mean==null) {
              cell.textContent='—';cell.title=entry?.error || (sum?.scanned_weight?'Нет точной позиции в топ-100':'Нет подтверждённого замера');
            } else {
              cell.append(element('strong',number.format(sum.mean)),element('small',sum.found+'/'+chosen));
              cell.title='Место '+number.format(sum.mean)+' · диапазон '+sum.range.join('–')+' · найдено '+sum.found+' из '+chosen+
                ' · измерено '+pct(sum.scanned_weight,c.total)+(entry.error?' · '+entry.error:'');
            }
          });
          if(!expanded.has(c.nm)) continue;
          const detail=body.insertRow().insertCell();detail.colSpan=columns;detail.className='bidder-detail';
          detail.append(element('small','Кампании '+(c.campaigns || [c.campaign]).join(', ')+' · '+
            (c.total==null?'Общее число показов недоступно':number.format(c.total)+' показов')));
          const dt=element('table');headers(dt,['Поисковый кластер','Показы','Вес']);
          const db=dt.createTBody();
          for(const k of c.clusters) {
            const tr=db.insertRow(), query=element('th',k.phrase), corrections=new Set();tr.append(query);tr.insertCell().textContent=number.format(k.weight);
            tr.insertCell().textContent=pct(k.weight,c.total);
            const mean=pooled?tr.insertCell():null;let total=0,n=0;
            for(const p of pp) {
              const obs=run.result.points[p.key]?.observations?.[k.phrase],cell=tr.insertCell(),nm=String(c.nm);
              if(k.selected && obs?.displayed_query) corrections.add(obs.displayed_query);
              const valid=obs && ['partial','ok'].includes(obs.state) && !obs.unverified?.includes(nm);
              const rank=valid && k.selected ? obs.ranks[nm] : null;
              if(typeof rank==='number'){total+=rank;n++;}
              cell.textContent=!k.selected?'·':valid?String(rank??'>100'):'—';
              cell.title=!k.selected?'Вне отбора':valid?(obs.at?new Date(obs.at).toLocaleString('ru-RU'):''):obs?.error || 'Нет подтверждённого замера';
            }
            if(corrections.size) query.append(element('small','WB показал: '+[...corrections].join(' / ')));
            if(mean){mean.textContent=n?number.format(total/n):'—';mean.title='ПВЗ с точной позицией: '+n+' из '+pp.length;}
          }
          detail.append(dt);
        }
      }
      function show(state) {
        online = state.online; run = state.run;
        if (!touched && run && !restoredId) {
          const stored = new Set(run.settings.pickups.map(p=>p.key));
          selected = new Set(points.filter(p=>stored.has(p.key)).map(p=>p.key));
          get('coverage').value = run.settings.coverage;
          options();
          if (catalogReady) {
            const ids = new Set(run.settings.skus || [210183919]);
            chosenSkus=new Set(catalog.filter(c=>c.available && ids.has(c.nm)).map(c=>c.nm));
            skuOptions();
          }
          restoredId = catalogReady && points.length>0;
        }
        const end = run ? Date.parse(run.day + 'T12:00:00Z') : null;
        get('period').textContent = run ? 'Веса за ' + formatDate(end - 13*86400000) + ' – ' + formatDate(end) +
          ' · цель ' + run.settings.coverage + '% · запуск ' + new Date(run.created*1000).toLocaleString('ru-RU') + (run.finished ? ' · ' + Math.round(run.finished - run.created) + ' с' : '') : '';
        let status = run ? (run.message || labels[run.state]) : (online ? 'Готов к ручному запуску' : 'Исполнитель Bidder не подключён');
        if (run?.total) {
          status += ' · Измерено ' + run.measured + ' из ' + run.total + ' · Пропущено ' + run.skipped;
          if (run.partial) status += ' · Частично ' + run.partial;
          if (run.errors) status += ' · С ошибкой ' + run.errors;
        }
        get('status').textContent = status;
        controls(); table();
      }
      async function refresh(token) {
        if (submitting || panel.hidden || token !== generation) return;
        try {
          if (optionsDirty || !points.length) {
            const [places, cards] = await Promise.allSettled([
              points.length ? Promise.resolve(null) : api('/pickups'), api('/skus')
            ]);
            if (token !== generation) return;
            if (places.status==='fulfilled' && places.value) {
              points=places.value.pickups;
              if (!selected.size && points.length && !touched) selected.add(points[0].key);
              options();
            }
            catalogReady=cards.status==='fulfilled';
            optionsDirty=!catalogReady || !points.length;
            if (catalogReady) {
              catalog=cards.value.skus; catalogVersion=cards.value.catalog_version??null; loadedAt=Date.now();
              const available=catalog.filter(c=>c.available);
              chosenSkus=new Set(available.filter(c=>chosenSkus.has(c.nm)).map(c=>c.nm));
              if (!touched && run) {
                const saved=new Set(run.settings.skus || [210183919]);
                chosenSkus=new Set(available.filter(c=>saved.has(c.nm)).map(c=>c.nm));
              } else if (!touched && !chosenSkus.size) {
                const first=available[0];
                if (first) chosenSkus.add(first.nm);
              }
              get('catalog-note').textContent=cards.value.note || '';
              skuOptions();
            } else get('catalog-note').textContent='Справочник временно недоступен';
          }
          let state;
          if (!verifyingId && busy() && run.result?.incremental && run.total>120) {
            const brief=await api('/runs/'+run.id+'/progress');
            if (token!==generation) return;
            if (['queued','running'].includes(brief.run.state)) {
              state={online:brief.online,run:{...run,...brief.run}};
            } else state=await api('/runs/'+run.id);
          } else state=await api(verifyingId ? '/runs/' + verifyingId : '/latest');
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
        if (token === generation && visible() && (busy() || !online || optionsDirty))
          timer = setTimeout(()=>refresh(token),online && !optionsDirty ? 1800 : 6000);
      }
      get('start').onclick = async () => {
        if (submitting || verifyingId || busy() || !get('coverage').checkValidity()) return;
        const args={coverage:Number(get('coverage').value),pickups:[...selected].sort(),skus:[...chosenSkus].sort((a,b)=>a-b),...(catalogVersion?{catalog_version:catalogVersion}:{})};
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
      get('filter').oninput=()=>skuOptions();
      get('sku-all').onchange=event=>{
        touched=true;chosenSkus=new Set(event.target.checked?catalog.filter(c=>c.available).map(c=>c.nm):[]);
        skuOptions();controls();
      };
      const pickers=Array.from(panel.querySelectorAll('.bidder-picker'));
      for(const picker of pickers) {
        picker.addEventListener('toggle',()=>{
          if(!picker.open) return;
          for(const other of pickers) if(other!==picker) other.open=false;
          if(picker.classList.contains('bidder-skus') && (Date.now()-loadedAt>60000 || get('catalog-note').textContent)) {
            optionsDirty=true;clearTimeout(timer);refresh(++generation);
          }
        });
        picker.addEventListener('keydown',event=>{if(event.key==='Escape'){picker.open=false;picker.querySelector('summary').focus();}});
      }
      document.addEventListener('pointerdown',event=>{for(const p of pickers) if(p.open && !p.contains(event.target)) p.open=false;});
      get('all').onchange = event => {
        touched = true;
        selected = new Set(event.target.checked ? points.map(p => p.key) : []);
        options(); controls(); table();
      };
      get('coverage').oninput = () => {touched=true;controls();};
      document.addEventListener('visibilitychange', () => {
        clearTimeout(timer);
        if (visible()) {optionsDirty=true;refresh(++generation);}
      });
      return {setActive(active) {
        panel.hidden=!active; clearTimeout(timer); const token=++generation;
        if (active) {optionsDirty=true;refresh(token);}
      }};
    })();
