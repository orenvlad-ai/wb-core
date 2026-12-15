    // This module only reads saved state or sends one durable command. It never starts a worker.
    const kcRoot = document.querySelector('[data-keyword-cleaner]');
    const kcNode = name => kcRoot.querySelector('[data-kc-' + name + ']');
    const kcBase = '/v1/sheet-vitrina-v1/ads/keyword-cleaner';
    const kc = {summary:null, reviews:[], history:[], reviewCursor:null, historyCursor:null, profile:null,
      loading:false, busy:false, stale:true, pending:null, timer:null, delay:1500, page:'overview', storageKey:null,
      manual:{targets:null,job:null,storageKey:null,timer:null,targetTimer:null,targetLoading:false,targetTouched:false,targetIdentity:null,polling:false,submitting:false,startedAt:null,run:null,targetError:null},
      batch:{eligibility:null,loading:false,error:null,selection:new Set(),selectionInitialized:false,allActive:false,pausedKeys:new Set(),selectionKey:null,selectionDropped:[],storageKey:null,rejectionKey:null,job:null,startedAt:null,timer:null,eligibilityTimer:null,polling:false,submitting:false,submitState:null,submitError:null,rechecking:false,details:new Map(),expanded:null,page:0,tableViews:new Map()}};
    const kcStates = {queued:'Ожидает проверки',accepted:'Проверка принята',running:'Проверка идёт',complete:'Выполнено',partial:'Выполнено частично',failed:'Не выполнено',stopped:'Остановлено',unresolved:'Проверяем результат WB',requires_review:'Требует разбора'};
    const kcReasons = {manual_grant_required:'Автоподключение к ручной чистке выключено.',preparation_required:'Проверим перед чисткой',dispatch_authority_revoked:'Допуск к чистке отозван или истёк.',current_card_drift:'Изменились свойства товара, влияющие на правила чистки. Проверьте совместимость, тип и рамку.',current_card_semantics_unavailable:'WB не подтвердил совместимость, тип или рамку товара. Чистка остановлена до проверки карточки.',approved_card_source_mismatch:'Утверждённая карточка не подтверждает профиль товара. Нужна проверка исходной базы.',card_evidence_unavailable:'Проверка карточек товара не пройдена. Откройте пары для точных причин.',not_initialized:'Чистка ещё не настроена на сервере.',worker_heartbeat_missing:'Исполнитель давно не сообщал о работе.',scheduled_run_overdue:'Проверка по расписанию не была принята вовремя.',last_scan_partial:'Последняя проверка завершилась с ошибками или неполными данными.',profile_required:'Нужна настройка товара.',campaign_unavailable:'Кампания недоступна для проверки.',campaign_sku_missing:'WB не подтвердил этот товар в кампании.',campaign_catalog_unavailable:'Не удалось получить названия кампаний от WB. Повторяем чтение.',catalog_timeout:'WB не ответил вовремя. Повторяем чтение списка.',unsupported_campaign_status:'Для этого статуса кампания пока недоступна для чистки.',not_approved:'Пара не допущена к ручной чистке.',sku_not_approved:'Товар не допущен к ручной чистке.',manual_profile_mismatch:'Профиль товара не соответствует кампании.',target_held:'Чистка этой пары приостановлена.',batch_target_ineligible:'Пара больше недоступна. Обновите список.',batch_catalog_stale:'Список кампаний устарел. Обновите данные.',contract_not_verified:'Для этой кампании возможность обработки ещё не подтверждена.',payment_type_not_cpm:'Кампания не использует CPM.',read_failed:'Не удалось получить ключи от WB.',read_timeout:'WB не ответил вовремя.',source_incomplete:'WB вернул неполные данные.',minus_pair_omitted:'WB не вернул полный список исключений. Доступные ключи показаны предварительно; запись заблокирована.',budget_exhausted:'За отведённое время удалось проверить часть кампаний.',rate_limit:'Ожидаем доступности WB после ограничения запросов.',manual_admission_unavailable:'Список кампаний сейчас недоступен. Обновите данные позже.',account_mismatch:'Аккаунт WB не совпадает с владельцем чистки.',owner_session_required:'Нужна сессия назначенного владельца.',wb_unavailable:'WB временно недоступен. Проверка продолжится.',readback_pending:'Ожидаем подтверждения списка исключений от WB.',statistics_missing:'Нет точной статистики WB для части ключей; изменение отложено.',registry_upgrade_required:'Требуется техническое обновление реестра. Ручной запуск пока недоступен.'};
    const kcWaitNotes={
      dispatch_permissions_missing:'Для службы чистки не настроены разрешения на обработку кампаний.',
      dispatch_authority_wait:'Ожидаем подтверждения допуска и актуального справочника товаров.',
      resource_wait:'Служба ждёт доступности хранилища.'
    };
    Object.assign(kcReasons,kcWaitNotes,{dispatch_authority_revoked:kcWaitNotes.dispatch_authority_wait});
    const kcManualStages={preparing:'Проверяем новые кампании, показы и расход WB',fetching:'Получаем ключи и статистику WB',scan_ready:'Сверяем доступные ключи',scan_apply_claimed:'Сверяем доступные ключи',classifying:'Сверяем правила товара',prepare_ready:'Готовим изменения',prepare_previewed:'Проверяем состав изменений',prepare_apply_claimed:'Готовим изменения',write_previewing:'Сверяем список исключений WB',write_ready:'Изменение готово к отправке',write_apply_claimed:'Проверяем результат записи в WB',finished:'Собираем результат'};
    const kcManualHistoryState={queued:'Ожидает проверки',running:'Проверка идёт',ambiguous:'Уточняем результат WB',complete:'Чистка завершена',partial:'Чистка завершена частично',failed:'Чистка не выполнена',no_change:'Новых изменений нет'};
    const kcManualWorkerNotes={busy:'Исполнитель занят текущей проверкой. Попробуйте позже.',waiting_wb:'Группа ждёт повторного чтения WB. Новая чистка начнётся после её завершения.',armed:'Ручная чистка будет доступна после выпуска сервиса.',deployment_wait:'Ручная чистка будет доступна после выпуска сервиса.',storage_wait:'Исполнитель временно не может продолжить работу. Повторяем проверку состояния.',down:'Исполнитель ручной чистки не отвечает. Попробуйте позже.',starting:'Исполнитель ручной чистки запускается.',not_attached:'Исполнитель ручной чистки ещё не подключён.'};
    const kcManualTerminal=new Set(['complete','partial','failed','no_change']);
    function kcText(name, value){kcNode(name).textContent=value == null ? '—' : String(value);}
    function kcMake(tag, cls, text){const node=document.createElement(tag);if(cls)node.className=cls;if(text!=null)node.textContent=String(text);return node;}
    function kcButton(text, action, disabled=false){const button=kcMake('button','button secondary',text);button.type='button';button.disabled=disabled;button.addEventListener('click',action);return button;}
    function kcDate(value){if(!value)return '—';const date=new Date(value);return Number.isNaN(date.valueOf())?'—':new Intl.DateTimeFormat('ru-RU',{timeZone:'Asia/Yekaterinburg',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}).format(date);}
    function kcReason(value){if(!value)return '';if(kcReasons[value])return kcReasons[value];return /[а-яё]/i.test(value)?String(value):'Не удалось подтвердить полноту проверки. Подробности сохранены в журнале.';}
    function kcError(code,error){return kcReason(error&&/[а-яё]/i.test(error)?error:code||error);}
    function kcManualActive(){return !!(kc.manual.job&&!kcManualTerminal.has(kc.manual.job.state));}
    function kcManualBlocksNew(){return kcManualActive()||!!(kc.manual.job&&kc.manual.job.state==='partial'&&kc.manual.job.can_recheck);}
    function kcManualSave(){if(!kc.manual.storageKey||!kc.manual.job)return;try{sessionStorage.setItem(kc.manual.storageKey,JSON.stringify({job_id:kc.manual.job.job_id,started_at:kc.manual.startedAt,target:kc.manual.targetIdentity}));}catch(_){kcMessage('Браузер не сохранил номер проверки. Не закрывайте страницу до завершения.');}}
    function kcManualAdopt(job){if(!job||!job.job_id)return;kcShowReceipt(job);const changed=!kc.manual.job||kc.manual.job.job_id!==job.job_id;kc.manual.job=job;if(changed){kc.manual.startedAt=Date.now();kc.manual.run=null;kc.manual.targetTouched=false;if(kc.manual.targetIdentity&&(kc.manual.targetIdentity.advert_id!==job.advert_id||kc.manual.targetIdentity.nm_id!==job.nm_id))kc.manual.targetIdentity=null;}kcManualSave();kcManualRender();kcManualSchedule();}
    function kcManualElapsed(){if(!kc.manual.startedAt)return '';const seconds=Math.max(0,Math.floor((Date.now()-kc.manual.startedAt)/1000));return seconds<60?seconds+' сек':Math.floor(seconds/60)+' мин '+(seconds%60)+' сек';}
    function kcManualRows(title,items){if(!Array.isArray(items)||!items.length)return null;const section=kcMake('div','kc-manual-group');section.append(kcMake('h3','',title));const list=kcMake('ul','kc-manual-list');items.forEach(item=>{const row=kcMake('li','');if(typeof item==='string')row.textContent=item;else if(item&&typeof item==='object'){row.append(kcMake('strong','',item.query||item.phrase||'Ключ'));if(item.reason)row.append(kcMake('span','',' · '+(kcReasons[item.reason]||item.reason)));if(item.rule_id||item.rule){const detail=kcMake('details','kc-note');detail.append(kcMake('summary','','Правило'),kcMake('span','',' '+(item.rule_id||item.rule)));row.append(detail);}}list.append(row);});section.append(list);return section;}
    function kcPhraseState(value,confirmed=false){const states={active:'Не исключён',allowed:'Не исключён',allow:'Не исключён',excluded:'Исключён',archived:'Архив',unknown:'Неизвестно'};if(value==null||value==='')return confirmed?'Не подтверждено':'—';return states[value]||String(value);}
    function kcPhraseTable(parent,key,scan,phrases,hasWriteRun){
      const section=kcMake('section','kc-phrase-detail'),known=Array.isArray(scan)||Array.isArray(phrases),rows=[],writeQueries=new Set((phrases||[]).map(item=>item.query));parent.append(section);
      if(Array.isArray(phrases))phrases.forEach(item=>{
        const confirmed=item.state==='confirmed'&&!!item.confirmed_at;
        const category=confirmed?(item.action==='return'?'returned':'confirmed'):['requires_review','rejected','failed','not_submitted'].includes(item.state)?'review':'pending';
        rows.push({query:item.query,category,reason:(item.controversial?'Решено автоматически: оставить; внесено в реестр спорных. ':'')+(item.reason||''),before:item.before,desired:item.desired,actual:confirmed?(item.confirmed_state||(item.action==='return'?'active':'excluded')):null});
      });
      if(Array.isArray(scan))scan.forEach(item=>{
        if(writeQueries.has(item.query))return;
        let category;
        if(item.technical_reason)category='deferred';
        else if(item.state==='pending_return'||item.state==='pending_exclude')category='pending';
        else if(item.observed_state==='excluded'&&item.verdict==='exclude')category='already';
        else if(item.controversial)category='controversial';
        else if(item.verdict==='allow')category='allowed';
        else category='review';
        if(category==='already'&&hasWriteRun&&!Array.isArray(phrases))return;
        rows.push({query:item.query,category,reason:item.technical_reason==='minus_pair_omitted'?'Предварительно: '+(item.reason||'решение недоступно')+'. Полный список исключений WB неизвестен; запись заблокирована.':item.technical_reason?'Нет точной статистики WB: изменение отложено':item.controversial?'Решено автоматически: оставить; внесено в реестр спорных. '+(item.reason||''):item.reason,before:item.before||item.observed_state,desired:item.desired,actual:category==='allowed'||category==='already'||category==='controversial'?item.observed_state:null});
      });
      const labels={all:(scan||[]).some(item=>item.preliminary)?'Доступные ключи · предварительно':'Проверенные ключи',confirmed:'Исключение подтверждено',returned:'Возврат подтверждён',allowed:'Оставлено без изменений',already:'Уже было исключено',controversial:'Спорное — оставить',deferred:'Технически отложено',review:'Требует разбора',pending:'Ожидает WB'},view=kc.batch.tableViews.get(key)||{filter:'all',page:0};kc.batch.tableViews.set(key,view);
      function draw(){
        section.replaceChildren();
        if(!known){section.append(kcMake('p','kc-note','Подробности ключей пока недоступны.'));return;}
        const controls=kcMake('div','kc-result-controls'),select=kcMake('select','input');select.setAttribute('aria-label','Фильтр ключей');
        for(const [value,label] of Object.entries(labels))select.append(new Option(label,value));
        select.value=view.filter;select.addEventListener('change',()=>{view.filter=select.value;view.page=0;draw();});
        controls.append(kcMake('span','kc-note','Ключи · '+rows.length),select);section.append(controls);
        const filtered=rows.filter(row=>view.filter==='all'||row.category===view.filter),pages=Math.max(1,Math.ceil(filtered.length/15));view.page=Math.min(view.page,pages-1);
        if(!filtered.length){section.append(kcMake('p','kc-note','Для этого фильтра ключей нет.'));return;}
        const wrap=kcMake('div','kc-result-table-wrap'),table=kcMake('table','kc-result-table'),head=kcMake('thead',''),heading=kcMake('tr','');
        for(const title of ['Ключ','Результат','Было WB','По правилу','Сейчас WB','Причина'])heading.append(kcMake('th','',title));
        head.append(heading);table.append(head);
        const body=kcMake('tbody','');filtered.slice(view.page*15,(view.page+1)*15).forEach(row=>{const tr=kcMake('tr','');
          for(const value of [row.query||'—',labels[row.category],kcPhraseState(row.before),kcPhraseState(row.desired),kcPhraseState(row.actual,true),row.reason?kcReason(row.reason):'—'])tr.append(kcMake('td','',value));body.append(tr);});
        table.append(body);wrap.append(table);section.append(wrap);
        if(pages>1){const pager=kcMake('div','kc-result-pager'),prev=kcButton('Назад',()=>{view.page--;draw();},view.page===0),next=kcButton('Далее',()=>{view.page++;draw();},view.page>=pages-1);pager.append(prev,kcMake('span','kc-note',(view.page+1)+' / '+pages),next);section.append(pager);}
      }
      draw();
    }
    function kcManualRenderResult(){const box=kcNode('manual-result'),job=kc.manual.job;box.replaceChildren();if(kcBatchCurrent()||!job||!kcManualTerminal.has(job.state))return;const title=((kc.pending?.path==='/manual-batches'||kc.batch.submitState==='rejected')?'Предыдущая ручная чистка · ':'')+{complete:'Чистка завершена',partial:'Чистка завершена частично',failed:'Чистка не выполнена',no_change:'Новых изменений нет'}[job.state];const card=kcMake('section','kc-manual-card');card.dataset.tone=job.state==='complete'||job.state==='no_change'?'success':'warning';card.append(kcMake('h3','',title));const target=(kc.manual.targets||[]).find(item=>item.advert_id===job.advert_id&&item.nm_id===job.nm_id),saved=kc.manual.targetIdentity&&kc.manual.targetIdentity.advert_id===job.advert_id&&kc.manual.targetIdentity.nm_id===job.nm_id?kc.manual.targetIdentity:null,identity=target||saved||{};card.append(kcMake('p','kc-note','Кампания: '+(identity.campaign_name?identity.campaign_name+' · ':'')+job.advert_id+'; товар: '+(identity.product_title?identity.product_title+' · ':'')+'WB '+job.nm_id+'.'));if(job.error_code||job.error)card.append(kcMake('p','kc-note',kcError(job.error_code,job.error)));
      const result=job.result&&typeof job.result==='object'?job.result:null,run=kc.manual.run,scan=Array.isArray(job.scan_decisions)?job.scan_decisions:null,phrases=run&&Array.isArray(run.phrases)?run.phrases:null,scanKnown=!!(scan&&(scan.length||job.scan_result!=null)),minusUnknown=job.scan_minus_known===false;
      const writeKnown=!job.write_run_id||!!phrases,writeQueries=new Set((phrases||[]).map(item=>item.query));const already=scan&&writeKnown?scan.filter(item=>item.observed_state==='excluded'&&item.verdict==='exclude'&&!writeQueries.has(item.query)):[];const alreadyQueries=new Set(already.map(item=>item.query));const allowed=scan?scan.filter(item=>item.verdict==='allow'&&item.observed_state==='active'&&!item.controversial&&!item.technical_reason&&!writeQueries.has(item.query)):[];const unchanged=scanKnown&&writeKnown?allowed.length+already.length:null;const reviewScan=scan?scan.filter(item=>item.verdict==='review'&&!item.technical_reason&&!alreadyQueries.has(item.query)&&!writeQueries.has(item.query)):[];
      const stats=kcMake('div','kc-manual-stats');const metrics=minusUnknown?[['Доступно ключей',scanKnown?scan.length:null],['Проверено полностью',null],['Предварительно исключить',scanKnown?scan.filter(item=>item.verdict==='exclude').length:null],['Предварительно оставить',scanKnown?scan.filter(item=>item.verdict==='allow').length:null],['WB подтвердил исключений',null],['Возвращено',null],['Без изменений',null]]:[['Проверено',scanKnown?scan.length:null],['WB подтвердил исключений',phrases?phrases.filter(item=>item.state==='confirmed'&&item.confirmed_at&&item.action!=='return').length:job.write_run_id?null:0],['Возвращено',phrases?phrases.filter(item=>item.state==='confirmed'&&item.confirmed_at&&item.action==='return').length:job.write_run_id?null:0],['Спорные',scanKnown?scan.filter(item=>item.controversial).length:null],['Отложено без статистики',scanKnown?scan.filter(item=>item.technical_reason).length:null],['Без изменений',unchanged],['Оставлено',scanKnown?allowed.length:null],['Уже были исключены',scanKnown&&writeKnown?already.length:null],['Требуют разбора',scanKnown?reviewScan.length+(phrases?phrases.filter(item=>['requires_review','rejected','not_submitted'].includes(item.state)).length:0):null],['Ожидают WB',phrases?phrases.filter(item=>!(item.state==='confirmed'&&item.confirmed_at)&&!['requires_review','rejected','not_submitted'].includes(item.state)).length:null]];for(const [label,count] of metrics){const stat=kcMake('div','kc-manual-stat');stat.append(kcMake('strong','',count==null?'—':count),document.createTextNode(label));stats.append(stat);}card.append(stats);
      if(job.scan_initial_empty_evidence)card.append(kcMake('p','kc-note',job.scan_initial_empty_evidence.basis==='new_search_cpm_first_fill_v1'
        ?'Новая поисковая кампания. WB не вернул список минус-фраз. Первое заполнение разрешено по данным запуска и истории кампании.'
        :'Начальный пустой список исключений подтверждён владельцем. WB не вернул пару; проверка выполнена на этом отдельном основании.'));
      if(typeof job.result==='string'&&/[а-яё]/i.test(job.result))card.append(kcMake('p','kc-note',job.result));
      if(result&&result.message)card.append(kcMake('p','kc-note',kcReason(result.message)));
      kcPhraseTable(card,'single:'+job.job_id,scan,phrases,!!job.write_run_id);
      if(run&&run.effective_state&&run.effective_state!=='complete')card.append(kcMake('p','kc-note','Состояние записи WB: '+(kcStates[run.effective_state]||kcReason(run.effective_state))+'.'));
      else if(!run&&scan&&scan.some(item=>item.state==='pending_exclude'||item.state==='pending_return'))card.append(kcMake('p','kc-note','Кандидаты на изменение найдены, но подтверждённого результата WB нет.'));
      if(job.state==='complete'&&!result&&!run)card.append(kcMake('p','kc-note','Подробный результат пока недоступен. Откройте историю или обновите данные.'));if(job.write_run_id&&!run)card.append(kcMake('p','kc-note','Подтверждения WB ещё не удалось загрузить. Обновите данные.'));if(job.state==='partial'&&job.can_recheck){card.append(kcMake('p','kc-note','Можно ещё раз прочитать результат WB. Исключения повторно не отправятся.'));card.append(kcButton('Проверить результат WB',kcManualRecheck,!kcEdit()||!kcManualWorkerReady()));}box.append(card);}
    function kcManualWorkerReady(){return !!(kc.summary&&['ready','busy'].includes(kc.summary.manual_worker_state)&&kc.summary.manual_worker_alive);}
    function kcManualNewReady(){return kcManualWorkerReady()&&!kc.summary.manual_queue_busy;}
    async function kcManualRecheck(){const job=kc.manual.job;if(!job||job.state!=='partial'||!job.can_recheck||!kcManualWorkerReady())return;await kcCommand('/manual-clean/'+encodeURIComponent(job.job_id)+'/recheck',{});}
    function kcManualRender(){const manual=kc.manual,job=manual.job,active=kcManualActive()&&!kcBatchCurrent(),stage=kcNode('manual-stage');stage.hidden=!(manual.submitting||active);kcNode('spinner').hidden=!(manual.submitting||active);if(manual.submitting&&!job)kcText('stage-text','Принимаем ручную проверку…');else if(job&&active){const phrase=job.state==='ambiguous'?'Уточняем результат WB':kcManualStages[job.stage]||'Проверка идёт';kcText('stage-text',phrase+(kcManualElapsed()?' · '+kcManualElapsed():'')+' · обновлено '+kcDate(job.updated_at));}kcManualRenderResult();
      const namedTargets=(manual.targets||[]).filter(target=>target.campaign_name&&target.product_title);const campaigns=new Map(namedTargets.map(target=>[String(target.advert_id),target.campaign_name]));const advert=kcNode('manual-advert'),nm=kcNode('manual-nm'),restoreJob=job&&!manual.targetTouched,previousAdvert=restoreJob?String(job.advert_id||''):advert.value,previousNm=restoreJob?String(job.nm_id||''):nm.value;advert.replaceChildren(new Option('Выберите кампанию',''));for(const [id,name] of campaigns)advert.append(new Option(name+' · '+id,id));if(campaigns.has(previousAdvert))advert.value=previousAdvert;nm.replaceChildren(new Option('Выберите товар',''));const products=namedTargets.filter(target=>String(target.advert_id)===advert.value);products.forEach(target=>{const option=new Option(target.product_title+' · '+target.nm_id+(target.can_prepare?' · проверим при запуске':target.profile_ready?'':' · нужен профиль'),String(target.nm_id));nm.append(option);});if(products.some(target=>String(target.nm_id)===previousNm))nm.value=previousNm;
      const selected=products.find(target=>String(target.nm_id)===nm.value);const settings=kc.summary&&kc.summary.settings;const ready=!!(settings&&settings.baseline_ready&&!settings.enabled&&kc.summary.registry_ready!==false);const canEdit=kcEdit()&&ready&&kcManualNewReady()&&!manual.submitting&&!kcManualBlocksNew()&&!kcBatchBusy()&&!kc.batch.submitting&&!manual.targetLoading&&!manual.targetError;advert.disabled=!canEdit||!namedTargets.length;nm.disabled=!canEdit||!advert.value;kcNode('run').disabled=!canEdit||!selected||(!selected.can_prepare&&(!selected.profile_ready||!!selected.held_reason));kcText('run',manual.submitting||active?'Чистим ключи…':'Почистить ключи');advert.title=advert.selectedOptions[0]?.textContent||'';nm.title=nm.selectedOptions[0]?.textContent||'';
      const exact=kcNode('selected-target'),jobTarget=job&&namedTargets.find(target=>target.advert_id===job.advert_id&&target.nm_id===job.nm_id),saved=manual.targetIdentity&&job&&manual.targetIdentity.advert_id===job.advert_id&&manual.targetIdentity.nm_id===job.nm_id?manual.targetIdentity:null;
      if(jobTarget){manual.targetIdentity={advert_id:job.advert_id,nm_id:job.nm_id,campaign_name:jobTarget.campaign_name,product_title:jobTarget.product_title};kcManualSave();}
      const knownJobTarget=job&&Number.isSafeInteger(job.advert_id)&&job.advert_id>0&&Number.isSafeInteger(job.nm_id)&&job.nm_id>0?{advert_id:job.advert_id,nm_id:job.nm_id}:null;
      const identity=selected||(!manual.targetTouched&&job&&(jobTarget||saved||knownJobTarget));exact.hidden=!identity;if(identity)exact.textContent='Выбрано: '+(identity.campaign_name||'Кампания')+' · кампания '+identity.advert_id+'; '+(identity.product_title||'товар WB')+' · товар WB '+identity.nm_id+'.';
      const note=active?'Чистим только выбранную пару.':manual.targetError?kcReason(manual.targetError):manual.targetLoading||!manual.targets?'Загружаем названия доступных кампаний и товаров…':!namedTargets.length?'Доступных кампаний с проверенными названиями пока нет. Обновите данные позже.':job&&job.state==='partial'&&job.can_recheck?'Сначала проверьте результат текущей операции WB.':selected?.can_prepare?'Проверим поисковую CPM и товар. Для нового подключения нужны показы или расход WB.':selected&&selected.held_reason?'Чистка этой пары приостановлена: '+kcReason(selected.held_reason):selected&&!selected.profile_ready?'Для этого товара сначала настройте профиль.':!ready?'Ручной режим ожидает настройки.':!kc.summary.configuration.can_edit?'Запуск доступен только назначенному владельцу.':!kcManualWorkerReady()?(kcManualWorkerNotes[kc.summary.manual_worker_state]||'Исполнитель ручной чистки пока недоступен.'):kc.summary.manual_queue_busy?'Предыдущее задание ещё выполняется или ожидает сверки.':selected?'Запуск касается только выбранной пары.':'Выберите кампанию, затем товар.';kcText('target-note',note);}
    async function kcManualTargets(refresh=false){clearTimeout(kc.manual.targetTimer);if(kcMode==='scheduled')return;try{const data=await kcGet('/targets'+(refresh?'?refresh=1':''));kc.manual.targets=Array.isArray(data.items)?data.items:[];kc.manual.targetLoading=!!data.loading;kc.manual.targetError=data.error||null;}catch(error){kc.manual.targetLoading=false;kc.manual.targetError=error.code||error.message||'manual_admission_unavailable';}kcManualRender();if((kc.manual.targetLoading||kc.manual.targetError)&&kcVisible()&&kcMode==='manual')kc.manual.targetTimer=setTimeout(()=>kcManualTargets(),kc.manual.targetError?5000:2000);}
    function kcManualSchedule(){clearTimeout(kc.manual.timer);if(kcMode==='scheduled'||!kcVisible()||!kcManualActive()||kc.manual.polling)return;kc.manual.timer=setTimeout(kcManualPoll,2000);}
    async function kcManualLoadRun(){const job=kc.manual.job;if(!job||!job.write_run_id||kc.manual.run)return;try{const run=await kcGet('/runs/'+encodeURIComponent(job.write_run_id));if(kc.manual.job&&kc.manual.job.job_id===job.job_id){kc.manual.run=run;kcManualRender();}}catch(_){kcMessage('Подробности записи WB пока недоступны. Нажмите «Обновить данные».');}}
    async function kcManualPoll(){const manual=kc.manual;if(kcMode==='scheduled'||!manual.job||manual.polling||!kcVisible())return;manual.polling=true;try{const job=await kcGet('/manual-clean/'+encodeURIComponent(manual.job.job_id));if(manual.job&&manual.job.job_id!==job.job_id)return;manual.job=job;
        // A batch child belongs to the accepted parent command. Poll its progress
        // without presenting the child's internal receipt as a new user action.
        if(!job.batch_id)kcShowReceipt(job);
        kcManualSave();if(kcNode('message').textContent.includes('Связь с проверкой прервалась'))kcMessage('');if(kcManualTerminal.has(job.state))await kcManualLoadRun();kcManualRender();if(kcManualTerminal.has(job.state)){if(kcNode('message').textContent.includes('Ручная проверка принята'))kcMessage('');kcRefreshTerminalSummary();}}catch(error){kcMessage(error.status===401?'Сессия закончилась. Войдите заново.':'Связь с проверкой прервалась. Повторяем чтение; новая запись не отправляется.');}finally{manual.polling=false;kcManualSchedule();}}
    async function kcManualStart(){if(kc.manual.submitting||kcManualBlocksNew()||kcNode('run').disabled)return;const advert_id=Number(kcNode('manual-advert').value),nm_id=Number(kcNode('manual-nm').value);if(!Number.isSafeInteger(advert_id)||!Number.isSafeInteger(nm_id)||advert_id<1||nm_id<1){kcMessage('Выберите кампанию и товар.');return;}const target=(kc.manual.targets||[]).find(item=>item.advert_id===advert_id&&item.nm_id===nm_id);if(target?.can_prepare)return kcSubmitSelection([target],false);kc.manual.targetIdentity=target?{advert_id,nm_id,campaign_name:target.campaign_name,product_title:target.product_title}:{advert_id,nm_id};kc.manual.targetTouched=false;kc.manual.submitting=true;kc.manual.job=null;kc.manual.run=null;kc.manual.startedAt=Date.now();kcManualRender();try{await kcCommand('/manual-clean',{advert_id,nm_id});}finally{kc.manual.submitting=false;kcManualRender();}}
    function kcBatchKey(item){return String(item.advert_id)+':'+String(item.nm_id);}
    function kcBatchBusy(){return !!(kc.batch.job&&!['complete','partial','failed'].includes(kc.batch.job.state));}
    function kcBatchCurrent(){const batch=kc.batch.job,manual=kc.manual.job;if(!batch)return false;if(!manual||kcBatchBusy()||manual.batch_id===batch.batch_id||!Array.isArray(batch.items))return true;if(batch.items.some(item=>item.job_id&&item.job_id===manual.job_id))return true;const batchTime=Date.parse(batch.created_at||batch.updated_at)||kc.batch.startedAt||0,manualTime=Date.parse(manual.created_at||manual.updated_at)||kc.manual.startedAt||0;return batchTime>=manualTime;}
    function kcBatchSave(){if(!kc.batch.storageKey||!kc.batch.job)return;try{sessionStorage.setItem(kc.batch.storageKey,JSON.stringify({batch_id:kc.batch.job.batch_id,started_at:kc.batch.startedAt}));}catch(_){kcMessage('Браузер не сохранил номер массовой чистки. Не закрывайте страницу до завершения.');}}
    function kcBatchSaveSelection(){if(!kc.batch.selectionKey)return;try{sessionStorage.setItem(kc.batch.selectionKey,JSON.stringify({keys:[...kc.batch.selection],allActive:kc.batch.allActive,paused:[...kc.batch.pausedKeys]}));}catch(_){kcMessage('Не удалось сохранить выбранные пары в этой вкладке.');}}
    function kcBatchAdopt(job){if(!job||!job.batch_id)return;kcShowReceipt(job);const changed=!kc.batch.job||kc.batch.job.batch_id!==job.batch_id;kc.batch.job=job;if(changed){kc.batch.startedAt=Date.parse(job.created_at||job.updated_at)||Date.now();kc.batch.expanded=null;kc.batch.page=0;kc.batch.details.clear();}kcBatchSave();kcBatchRender();kcBatchSchedule();}
    function kcBatchNumber(value){return Number.isInteger(value)&&value>=0?String(value):'—';}
    function kcBatchTarget(item){return (item.campaign_name||'Кампания '+item.advert_id)+' · '+item.advert_id+' / '+(item.product_title||'товар WB '+item.nm_id)+' · WB '+item.nm_id;}
    function kcBatchStatus(state){return ({deployment_blocked:'Выпуск не завершён',start_wait:'Ожидает повторной попытки',not_started:'Не запущено',pending:'Ожидает',catalog_wait:'Ожидаем каталог WB',missed:'Пропущено',no_targets:'Нет доступных пар',queued:'Ожидает',running:'Проверяем',retry_wait:'Ожидает WB',attention_required:'Требуется уточнение',complete:'Выполнено',partial:'Частично',failed:'Ошибка',no_change:'Без изменений',skipped:'Пропущено'})[state]||'Статус уточняется';}
    function kcBatchErrorText(code){return code==='catalog_timeout'?'WB не ответил вовремя. Повторяем чтение списка; выбранные пары сохранены.':code==='campaign_catalog_unavailable'?'Не удалось загрузить список кампаний. Повторяем чтение.':kcReason(code);}
    function kcBatchCanStart(){const settings=kc.summary&&kc.summary.settings;return kcEdit()&&!!(settings&&settings.baseline_ready&&!settings.enabled&&kc.summary.registry_ready!==false)&&kcManualNewReady()&&!kcManualBlocksNew()&&!kcBatchBusy()&&!kc.batch.submitting&&!kc.batch.loading&&!kc.batch.error;}
    function kcBatchSelectable(item,data){return !!(item&&item.payment_type==='cpm'&&(item.eligible||item.can_prepare)&&data.categories?.[item.status]?.selectable);}
    function kcBatchReconcileSelection(items,data){const batch=kc.batch,byKey=new Map(items.map(item=>[kcBatchKey(item),item]));let changed=false;if(!batch.selectionInitialized){batch.selection=new Set(items.filter(item=>item.status==='active'&&kcBatchSelectable(item,data)).map(kcBatchKey));batch.selectionInitialized=true;batch.allActive=true;changed=true;}
      if(batch.allActive&&data.onboarding_enabled)for(const item of items){if(item.status==='active'&&kcBatchSelectable(item,data)&&!batch.selection.has(kcBatchKey(item))){batch.selection.add(kcBatchKey(item));changed=true;}}
      const dropped=[];
      for(const key of batch.selection){
        const item=byKey.get(key),wasPaused=batch.pausedKeys.has(key);
        if(kcBatchSelectable(item,data)&&((item.status==='paused')===wasPaused||batch.allActive&&item.status==='active')){
          if(wasPaused&&item.status==='active'){batch.pausedKeys.delete(key);changed=true;}
          continue;
        }
        batch.selection.delete(key);batch.pausedKeys.delete(key);changed=true;
        dropped.push({key,reason:item?(item.reason||data.categories?.[item.status]?.reason||'Статус кампании изменился'):'Пара отсутствует в текущем подтверждённом CPM-каталоге'});
      }
      if(dropped.length)batch.selectionDropped=dropped;if(changed)kcBatchSaveSelection();}
    function kcSelectPair(item,checked){
      const key=kcBatchKey(item);
      if(checked)kc.batch.selection.add(key);else kc.batch.selection.delete(key);
      if(checked&&item.status==='paused')kc.batch.pausedKeys.add(key);else kc.batch.pausedKeys.delete(key);
    }
    function kcBatchRenderChoices(){const batch=kc.batch,list=kcNode('batch-choices');list.replaceChildren();const data=batch.eligibility,ready=!!(data&&!batch.loading&&!data.loading&&!batch.error&&!data.error),items=ready&&Array.isArray(data.items)?data.items.filter(item=>item.payment_type==='cpm'):[];if(batch.loading){list.append(kcMake('p','kc-note kc-empty','Загружаем точный список доступных пар…'));}else if(batch.error||(data&&data.error)){list.append(kcMake('p','kc-alert',kcBatchErrorText(batch.error||data.error)),kcButton('Повторить загрузку',()=>kcBatchEligibility(true)));}else if(!data||data.loading){list.append(kcMake('p','kc-note kc-empty','Загружаем точный список доступных пар…'));}else if(!items.some(item=>item.status==='active'||item.status==='paused')){list.append(kcMake('p','kc-note kc-empty','Активных и приостановленных CPM-пар пока нет.'));}
      const counts=ready&&data.counts||{};kcText('batch-overview','CPM-пары: '+(ready&&counts.unknown==null?'получено ':'всего ')+kcBatchNumber(counts.total)+' · готовы '+kcBatchNumber(counts.eligible)+' · требуют настройки '+kcBatchNumber(counts.profile_required)+(counts.unknown==null||counts.unknown>0?' · без подтверждения '+kcBatchNumber(counts.unknown):''));
      if(ready)kcBatchReconcileSelection(items,data);
      if(ready&&counts.onboarding_blocked)list.append(kcMake('p','kc-alert','Автоподключение выключено. Вне чистки останутся '+counts.onboarding_blocked+' активных поисковых CPM. Для запуска только части кампаний отметьте их вручную.'));
      else if(ready&&data.onboarding_enabled)list.append(kcMake('p','kc-note',batch.allActive?'Перед запуском обновим список всех активных CPM. Новые поисковые кампании с показами или расходом проверим и добавим в эту же чистку.':'Проверим только отмеченные кампании. Чтобы обновить весь список перед запуском, выберите группу «Активные».'));
      if(ready&&batch.selectionDropped.length){const notice=kcMake('div','kc-alert');notice.append(kcMake('strong','','Из выбора сняты недоступные пары:'));batch.selectionDropped.forEach(item=>notice.append(kcMake('p','kc-note',item.key+' · '+kcReason(item.reason))));list.append(notice);}
      const categories=kcNode('batch-categories');categories.replaceChildren();for(const [status,title] of [['active','Активные'],['paused','Приостановленные'],['completed','Завершённые'],['archive','Архив']]){const category=data&&data.categories&&data.categories[status],group=items.filter(item=>item.status===status),selectable=group.filter(item=>kcBatchSelectable(item,data)),selected=selectable.filter(item=>batch.selection.has(kcBatchKey(item)));const label=kcMake('label','kc-batch-category'),input=kcMake('input','');input.type='checkbox';input.dataset.kcBatchCategory=status;input.disabled=!category||!category.selectable||!selectable.length;input.checked=!!selectable.length&&selected.length===selectable.length;input.indeterminate=selected.length>0&&selected.length<selectable.length;input.addEventListener('change',()=>{if(status==='active'){batch.allActive=input.checked;batch.selectionDropped=[];}selectable.forEach(item=>kcSelectPair(item,input.checked));kcBatchSaveSelection();kcBatchRenderChoices();});const text=kcMake('span','');text.append(kcMake('strong','',title+' · всего '+(ready?group.length:'—')));if(ready){const profileRequired=group.filter(item=>item.reason==='profile_required').length,otherUnavailable=group.length-selectable.length-profileRequired;const preparing=selectable.filter(item=>item.can_prepare).length;let detail='Готовы '+(selectable.length-preparing)+(preparing?' · проверим при запуске '+preparing:'')+' · выбрано '+selected.length;if(profileRequired)detail+=' · требуют настройки '+profileRequired;if(otherUnavailable>0)detail+=' · прочие недоступны '+otherUnavailable;text.append(kcMake('small','',detail));}if(input.disabled)text.append(kcMake('small','',!ready?((batch.error||(data&&data.error))?kcBatchErrorText(batch.error||data.error):'Ожидаем список кампаний.') :kcReason(category&&category.reason||'Нет доступных пар')));label.setAttribute('aria-disabled',input.disabled?'true':'false');label.append(input,text);categories.append(label);}
      const choices=items.filter(item=>['active','paused','completed','archive'].includes(item.status)||item.status==='other'&&item.admitted).sort((a,b)=>Number(b.eligible)-Number(a.eligible)||Number(a.status!=='active')-Number(b.status!=='active')||String(a.campaign_name||'').localeCompare(String(b.campaign_name||''),'ru')||a.advert_id-b.advert_id||a.nm_id-b.nm_id);choices.forEach(item=>{const key=kcBatchKey(item),selectable=kcBatchSelectable(item,data),category=data.categories&&data.categories[item.status],row=kcMake('label','kc-batch-choice'),input=kcMake('input','');input.type='checkbox';input.value=key;input.checked=batch.selection.has(key);input.disabled=!selectable;input.addEventListener('change',()=>{if(item.status==='active')batch.allActive=false;kcSelectPair(item,input.checked);batch.selectionDropped=[];kcBatchSaveSelection();kcBatchRenderChoices();});const text=kcMake('span','');text.append(kcMake('strong','',item.campaign_name||'Кампания '+item.advert_id),kcMake('small','kc-note',(item.product_title||'Товар WB '+item.nm_id)+' · '+item.advert_id+' / WB '+item.nm_id+' · '+({active:'активна',paused:'приостановлена',completed:'завершена',archive:'архив'}[item.status]||'статус не подтверждён')+(item.can_prepare?' · проверим перед чисткой':selectable?'': ' · '+kcReason(item.reason||(category&&category.reason)||'Недоступна для ручной чистки'))));row.append(input,text);list.append(row);});
      if(!ready){kcText('batch-count',batch.selection.size?'Сохранён выбор: '+batch.selection.size+' пар. Допуск пока не подтверждён.':'Допуск пар пока не подтверждён.');const start=kcNode('batch-start');start.textContent='Почистить выбранные — '+batch.selection.size;start.disabled=true;return;}
      kcText('batch-count','Выбрано доступных пар: '+batch.selection.size+(batch.selectionDropped.length?' · снято недоступных: '+batch.selectionDropped.length:'')+'.');const start=kcNode('batch-start');start.textContent=batch.allActive&&data.onboarding_enabled?'Сверить все активные'+(items.some(i=>i.status==='paused'&&batch.selection.has(kcBatchKey(i)))?' и выбранные на паузе':''):'Сверить выбранные — '+batch.selection.size;start.disabled=!!(batch.allActive&&counts.onboarding_blocked)||!kcBatchCanStart()||!!(data&&data.loading)||!!(data&&data.error)||!batch.selection.size;}
    async function kcBatchEligibility(refresh=false){clearTimeout(kc.batch.eligibilityTimer);kc.batch.loading=true;kcBatchRenderChoices();try{const data=await kcGet('/manual-batches/eligibility'+(refresh?'?refresh=1':''));kc.batch.eligibility=data;kc.batch.error=data.error||null;}catch(error){kc.batch.error=error.code||(!error.status?'campaign_catalog_unavailable':error.message||'manual_admission_unavailable');}finally{kc.batch.loading=false;kcBatchRenderChoices();if(kcNode('batch-dialog').open&&(kc.batch.error||kc.batch.eligibility&&kc.batch.eligibility.loading))kc.batch.eligibilityTimer=setTimeout(()=>kcBatchEligibility(),kc.batch.error?5000:2000);}}
    function kcBatchOpen(){const dialog=kcNode('batch-dialog');if(!dialog.open)dialog.showModal();kcBatchEligibility(true);}
    function kcBatchClose(){const dialog=kcNode('batch-dialog');clearTimeout(kc.batch.eligibilityTimer);if(dialog.open)dialog.close();kcNode('batch-open').focus();}
    function kcBatchPersistPending(){if(!kc.storageKey||!kc.pending)return false;try{sessionStorage.setItem(kc.storageKey,JSON.stringify(kc.pending));return true;}catch(_){kcMessage('Браузер не может сохранить номер запуска. Не закрывайте страницу до выяснения результата.');return false;}}
    function kcBatchRejected(reason){kc.batch.submitState='rejected';kc.batch.submitError=reason;if(kc.batch.rejectionKey)try{sessionStorage.setItem(kc.batch.rejectionKey,JSON.stringify({previous_batch_id:kc.batch.job?.batch_id||null,reason}));}catch(_){}kcClearPending();kcMessage('Запуск не принят. '+reason);}
    const kcBatchPause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
    async function kcBatchStart(){const data=kc.batch.eligibility;if(!data||data.loading||data.error||!kcBatchCanStart()||kcNode('batch-start').disabled)return;const selected=data.items.filter(item=>kcBatchSelectable(item,data)&&kc.batch.selection.has(kcBatchKey(item)));if(selected.length!==kc.batch.selection.size){kcBatchRenderChoices();kcMessage('Список доступных пар изменился. Проверьте выбор перед запуском.');return;}if(!selected.length)return;return kcSubmitSelection(selected,kc.batch.allActive&&data.onboarding_enabled===true);}
    async function kcSubmitSelection(selected,allActive){if(!kcBatchCanStart())return;const targets=selected.map(item=>({advert_id:item.advert_id,nm_id:item.nm_id})),paused_keys=selected.filter(item=>item.status==='paused'&&kc.batch.pausedKeys.has(kcBatchKey(item))).map(kcBatchKey),selected_categories=paused_keys.length?['active','paused']:['active'];kc.pending={path:'/manual-batches',request_id:crypto.randomUUID(),body:{selected_categories,targets,...(paused_keys.length?{paused_keys}:{}),...(allActive?{all_active:true}:{})},attempts:0,checks:0,retry_receipt:false,definite_only:true,retry_after_ms:1000};if(!kcBatchPersistPending()){kc.pending=null;return;}if(kc.batch.rejectionKey)try{sessionStorage.removeItem(kc.batch.rejectionKey);}catch(_){}kc.batch.submitState=null;kc.batch.submitError=null;if(kcNode('batch-dialog').open)kcBatchClose();await kcBatchDrive('post');}
    async function kcBatchDrive(first,manual=false){if(!kc.pending||kc.pending.path!=='/manual-batches'||kc.busy)return;const pending=kc.pending,batch=kc.batch;if(manual)pending.checks=0;kc.busy=true;batch.submitting=true;let next=first;try{for(let turn=0;turn<10&&kc.pending===pending;turn++){
        if(next==='post'){if(pending.attempts>=3){batch.submitState='waiting';break;}batch.submitState='sending';kcBatchRender();pending.attempts++;pending.retry_receipt=false;kcBatchPersistPending();let response,payload;try{({response,body:payload}=await kcFetch(kcBase+'/manual-batches',{method:'POST',credentials:'same-origin',headers:{Accept:'application/json','Content-Type':'application/json','X-WB-Keyword-Cleaner-CSRF':'1'},body:JSON.stringify({...pending.body,request_id:pending.request_id})}));}catch(_){pending.definite_only=false;kcBatchPersistPending();batch.submitState='checking';next='get';continue;}
          if(response.status===202&&payload.batch_id){kcOutcome(payload);kcClearPending();batch.submitState='accepted';kcMessage('Массовая чистка принята.');break;}
          if(response.status>=400&&response.status<500&&response.status!==429){kcBatchRejected(payload.error||'Команда не принята сервером.');break;}
          pending.retry_receipt=response.status===503&&payload.definitively_not_accepted===true&&payload.request_id===pending.request_id&&['storage_rolled_back','manual_worker_unavailable','registry_upgrade_required'].includes(payload.code);if(!pending.retry_receipt)pending.definite_only=false;pending.retry_after_ms=Math.min(5000,Math.max(1000,Number(payload.retry_after_ms)||1000));kcBatchPersistPending();batch.submitState='checking';next='get';continue;}
        batch.submitState='checking';kcBatchRender();pending.checks++;kcBatchPersistPending();try{const saved=await kcGet('/requests/'+encodeURIComponent(pending.request_id));if(saved&&saved.batch_id){kcOutcome(saved);kcClearPending();batch.submitState='accepted';kcMessage('Массовая чистка принята.');break;}throw new Error('unexpected request result');}catch(error){if(error.status===404&&pending.retry_receipt&&pending.definite_only===true){if(pending.attempts<3){await kcBatchPause(pending.retry_after_ms);next='post';continue;}kcBatchRejected('После повторных попыток. Можно запустить снова.');break;}if(pending.checks>=6){batch.submitState='waiting';kcMessage('Приём запуска пока не подтверждён. Номер запроса сохранён; проверьте результат.');break;}await kcBatchPause(2000);next='get';}}
      if(kc.pending===pending&&batch.submitState!=='waiting'){batch.submitState='waiting';kcMessage('Приём запуска пока не подтверждён. Номер запроса сохранён; проверьте результат.');}}
      finally{batch.submitting=false;kc.busy=false;kcRender();await kcLoad();}}
    function kcBatchSchedule(){clearTimeout(kc.batch.timer);if(kcMode==='scheduled'||!kcVisible()||!kcBatchBusy()||kc.batch.polling)return;kc.batch.timer=setTimeout(kcBatchPoll,kc.batch.job?.state==='retry_wait'?10000:2000);}
    function kcRefreshTerminalSummary(retries=8){if(kc.loading){if(retries>0)setTimeout(()=>kcRefreshTerminalSummary(retries-1),250);return;}kcLoad();}
    async function kcBatchPoll(){const batch=kc.batch;if(kcMode==='scheduled'||!batch.job||batch.polling||!kcVisible())return;batch.polling=true;try{const old=batch.job,job=await kcGet('/manual-batches/'+encodeURIComponent(old.batch_id));if(!batch.job||batch.job.batch_id!==job.batch_id)return;const changed=old.updated_at!==job.updated_at||old.state!==job.state;if(changed)batch.details.clear();batch.job=job;kcBatchSave();if(kcNode('message').textContent.includes('Связь с массовой чисткой прервалась'))kcMessage('');kcRender();if(changed&&batch.expanded!=null)kcBatchLoadDetail(batch.expanded);if(changed&&['complete','partial','failed'].includes(job.state))kcRefreshTerminalSummary();}catch(error){kcMessage(error.status===401?'Сессия закончилась. Войдите заново.':'Связь с массовой чисткой прервалась. Повторяем только чтение результата.');}finally{batch.polling=false;kcBatchSchedule();}}
    async function kcBatchLoadDetail(index){const batch=kc.batch,job=batch.job;if(!job||batch.details.has(index))return;try{const detail=await kcGet('/manual-batches/'+encodeURIComponent(job.batch_id)+'/items/'+index);if(batch.job&&batch.job.batch_id===job.batch_id){batch.details.set(index,detail);kcBatchRender();}}catch(_){kcMessage('Не удалось загрузить ключи этой пары. Нажмите «Подробности» ещё раз.');batch.expanded=null;kcBatchRender();}}
    async function kcBatchDetail(index){const batch=kc.batch;if(!batch.job)return;if(batch.expanded===index){batch.expanded=null;kcBatchRender();return;}batch.expanded=index;kcBatchRender();kcBatchLoadDetail(index);}
    async function kcBatchRecheck(job){const batch=kc.batch;if(!job||!job.job_id||!job.can_recheck||!kcManualWorkerReady()||batch.rechecking)return;batch.rechecking=true;batch.details.delete(batch.expanded);kcBatchRender();try{await kcCommand('/manual-clean/'+encodeURIComponent(job.job_id)+'/recheck',{});}finally{batch.rechecking=false;batch.details.delete(batch.expanded);await kcBatchPoll();if(batch.expanded!=null)kcBatchLoadDetail(batch.expanded);}}
    async function kcBatchResume(){const batch=kc.batch,job=batch.job;if(!job||!job.can_resume||!kcManualWorkerReady()||batch.rechecking)return;batch.rechecking=true;kcBatchRender();try{const result=await kcCommand('/manual-batches/'+encodeURIComponent(job.batch_id)+'/resume',{});if(result)kcMessage('Продолжаем сохранённую группу. Пара с изменённым списком исключений остаётся на разборе.');}finally{batch.rechecking=false;await kcBatchPoll();kcBatchRender();}}
    function kcBatchRender(){const batch=kc.batch,job=batch.job,pending=kc.pending&&kc.pending.path==='/manual-batches',active=kcBatchBusy()&&kcBatchCurrent(),stage=kcNode('batch-stage');stage.hidden=!(pending||batch.submitState==='rejected'||active);kcNode('batch-recover').hidden=!pending;kcNode('batch-recover').disabled=kc.busy;kcNode('batch-spinner').hidden=!((pending&&batch.submitState!=='waiting')||(active&&!['attention_required','retry_wait'].includes(job.state)));if(pending)kcText('batch-stage-text',batch.submitState==='sending'?'Отправляем запрос на запуск…':batch.submitState==='waiting'?'Приём запуска не подтверждён. Запрос '+kc.pending.request_id+' сохранён; доступна только проверка приёма.':'Проверяем приём того же запроса сервером…');else if(batch.submitState==='rejected')kcText('batch-stage-text','Запуск не принят. '+kcReason(batch.submitError));else if(job&&active){const target=job.current_target,identity=target&&typeof target==='object'?kcBatchTarget(target):'',progress=kcBatchNumber(job.done_count)+' / '+kcBatchNumber(job.selected_count);kcText('batch-stage-text',(kcManualStages[job.stage]||kcBatchStatus(job.state))+(identity?' · '+identity:'')+' · '+progress+' пар'+(job.next_retry_at?' · следующее чтение '+kcDate(job.next_retry_at):'')+' · обновлено '+kcDate(job.updated_at));}
      kcNode('batch-open').disabled=!kc.summary||!kc.summary.configuration.can_edit||kcBatchBusy()||kcManualBlocksNew()||kc.busy||!!kc.pending||batch.submitting;const box=kcNode('batch-result');box.replaceChildren();if(!kcBatchCurrent()||!job||!Array.isArray(job.items))return;const card=kcMake('section','kc-manual-card');card.dataset.tone=['partial','failed','attention_required'].includes(job.state)?'warning':'success';card.append(kcMake('h3','',((kc.pending&&job.batch_id!==kc.pending.request_id||batch.submitState==='rejected')?'Предыдущая массовая чистка · ':'Массовая чистка · ')+kcBatchStatus(job.state)));const aggregate=kcMake('p','kc-note','Пар: '+kcBatchNumber(job.selected_count)+' · обработано: '+kcBatchNumber(job.done_count)+' · завершено пар: '+kcBatchNumber(job.completed_count==null&&job.confirmed_count!=null&&job.no_change_count!=null?Number(job.confirmed_count)+Number(job.no_change_count):job.completed_count)+' · без новых изменений: '+kcBatchNumber(job.no_change_count)+' · частично: '+kcBatchNumber(job.partial_count)+' · ошибок: '+kcBatchNumber(job.failed_count)+' · на разборе: '+kcBatchNumber(job.held_count)+' · ожидают WB: '+kcBatchNumber(job.waiting_count)+' · ещё не начато: '+kcBatchNumber(job.not_started_count)+' · пропущено: '+kcBatchNumber(job.skipped_count));card.append(aggregate);kcOnboardingReport(card,job.onboarding);if(job.error_code||job.error)card.append(kcMake('p','kc-alert',kcError(job.error_code,job.error)));if(job.can_resume){card.append(kcMake('p','kc-alert','Одна пара остановлена из-за изменения списка исключений WB. Она остаётся на разборе; следующие пары ещё не запускались.'));card.append(kcButton('Продолжить остальные пары этой группы',()=>kcBatchResume(),!kcEdit()||!kcManualWorkerReady()||batch.rechecking));}if(job.state==='attention_required'&&Number.isInteger(job.current_index)){const current=job.items[job.current_index];if(current&&current.job_id&&current.can_recheck){const label=current.delivery_state==='local_prepared'?'Проверить подготовленную запись и продолжить':'Уточнить результат и продолжить';card.append(kcButton(label,()=>kcBatchRecheck(current),!kcEdit()||!kcManualWorkerReady()||batch.rechecking));}}
      const wrap=kcMake('div','kc-result-table-wrap'),table=kcMake('table','kc-result-table'),head=kcMake('thead',''),headRow=kcMake('tr','');for(const title of ['Кампания / товар','Итог','Проверено','Исключено','Возвращено','Без изменений','Спорные','Отложено',''])headRow.append(kcMake('th','',title));head.append(headRow);table.append(head);const body=kcMake('tbody',''),pages=Math.max(1,Math.ceil(job.items.length/10));batch.page=Math.min(batch.page,pages-1);job.items.slice(batch.page*10,(batch.page+1)*10).forEach(item=>{const row=kcMake('tr','');const name=kcMake('td','');name.append(kcMake('strong','kc-batch-target-name',item.campaign_name||'Кампания '+item.advert_id),kcMake('span','kc-note kc-batch-target-sub',(item.product_title||'Товар WB '+item.nm_id)+' · '+item.advert_id+' / WB '+item.nm_id+' · '+({active:'активна',paused:'приостановлена',completed:'завершена',archive:'архив'}[item.selected_status]||'статус неизвестен')));const status=kcMake('td','kc-batch-status',item.review_required?'Требует разбора':kcBatchStatus(item.state));if(item.minus_known===false)status.append(kcMake('p','kc-note','Доступно ключей: '+kcBatchNumber(item.observed_only)+' · предварительно; полный список исключений неизвестен.'));if(item.error_code||item.error)status.append(kcMake('p','kc-note',kcError(item.error_code,item.error)));if(item.next_retry_at)status.append(kcMake('p','kc-note','Повторное чтение: '+kcDate(item.next_retry_at)));if(item.delivery_state==='wb_pending'&&item.pending_count>0)status.append(kcMake('p','kc-note','Ожидают подтверждения WB: '+item.pending_count));else if(item.delivery_state==='local_prepared'&&item.not_sent_count>0)status.append(kcMake('p','kc-note','Подготовлено, отправка не подтверждена: '+item.not_sent_count));else if(item.delivery_state==='not_sent'&&item.not_sent_count>0)status.append(kcMake('p','kc-note','Не отправлено в WB: '+item.not_sent_count));row.append(name,status);for(const value of [item.checked_total,item.confirmed_excluded,item.returned,item.unchanged,item.controversial,item.deferred_count])row.append(kcMake('td','kc-number-cell',kcBatchNumber(value)));const detailCell=kcMake('td','');detailCell.append(kcButton(batch.expanded===item.index?'Свернуть':'Подробности',()=>kcBatchDetail(item.index)));row.append(detailCell);body.append(row);if(batch.expanded===item.index){const detailRow=kcMake('tr',''),cell=kcMake('td','');cell.colSpan=9;const detail=batch.details.get(item.index);if(detail){const child=detail.job||{},run=detail.run||null;kcPhraseTable(cell,'batch:'+job.batch_id+':'+item.index,child.scan_decisions,run&&run.phrases,!!child.write_run_id);if(item.review_required&&Array.isArray(item.drift_queries)){cell.append(kcMake('p','kc-alert','Список исключений WB изменился. Пара удержана для разбора; ключи автоматически не исключались повторно.'));for(const drift of item.drift_queries)cell.append(kcMake('p','kc-note',(drift.query||'Ключ без названия')+' · '+(drift.verdict==='allow'?'Согласованное решение: оставить':drift.verdict==='exclude'?'Согласованное решение: исключить':'Решение требует проверки')+' · Сейчас отсутствует в исключениях WB'));}if(child.state==='partial'&&child.can_recheck)cell.append(kcButton('Уточнить результат и продолжить',()=>kcBatchRecheck(child),!kcEdit()||!kcManualWorkerReady()||batch.rechecking));}else cell.append(kcMake('p','kc-note','Загружаем ключи и причины…'));detailRow.append(cell);body.append(detailRow);}});table.append(body);wrap.append(table);card.append(wrap);if(pages>1){const pager=kcMake('div','kc-result-pager');pager.append(kcButton('Назад',()=>{batch.page--;batch.expanded=null;kcBatchRender();},batch.page===0),kcMake('span','kc-note','Пары '+(batch.page*10+1)+'–'+Math.min(job.items.length,(batch.page+1)*10)+' из '+job.items.length),kcButton('Далее',()=>{batch.page++;batch.expanded=null;kcBatchRender();},batch.page>=pages-1));card.append(pager);}box.append(card);}
    function kcVisible(){return !!kcRoot && !kcRoot.hidden && kcRoot.getClientRects().length>0 && !document.hidden;}
    function kcEdit(){return !kc.busy && !kc.pending && !kc.stale && !!(kc.summary&&kc.summary.configuration.can_edit);}
    function kcMessage(text){kcText('message',text);}
    async function kcFetch(url,options){const controller=new AbortController();const deadline=setTimeout(()=>controller.abort(),10000);try{const response=await fetch(url,{...options,signal:controller.signal});const body=await response.json();return {response,body};}catch(error){if(error&&error.name==='AbortError'){const timeout=new Error('WB не ответил вовремя. Повторяем чтение списка.');timeout.code='catalog_timeout';throw timeout;}throw error;}finally{clearTimeout(deadline);}}
    async function kcGet(path){const {response,body}=await kcFetch(kcBase+path,{credentials:'same-origin',cache:'no-store',headers:{Accept:'application/json'}});if(!response.ok){const error=new Error(body.error||'Не удалось загрузить данные.');error.status=response.status;error.code=body.code;throw error;}return body;}
    function activateAdsSection(name) {
      const selected = ['keyword-cleaner', 'bidder'].includes(name) ? name : 'bids';
      document.querySelectorAll('[data-ads-section]').forEach(button =>
        button.setAttribute('aria-pressed', String(button.dataset.adsSection === selected)));
      adsPanelNode.hidden = selected !== 'bids';
      kcRoot.hidden = selected !== 'keyword-cleaner';
      bidderPanel.setActive(selected === 'bidder');
      const url = new URL(window.location.href);
      if (selected === 'bids') url.searchParams.delete('ads_tab');
      else url.searchParams.set('ads_tab', selected);
      if (selected !== 'keyword-cleaner') url.searchParams.delete('cleaner_view');
      window.history.replaceState({}, '', url);
      clearTimeout(kc.timer);
      clearTimeout(kc.manual.timer);
      clearTimeout(kc.batch.timer);
      clearTimeout(kcScheduledTimer);
      clearTimeout(kc.manual.targetTimer);
      if (selected === 'bids') {
        ensureAdsLoaded();
      } else if (selected === 'keyword-cleaner') {
        const view=url.searchParams.get('cleaner_view') || 'overview';
        kcPage(view, false);
        if(view==='scheduled'||(kcMode==='scheduled'&&kc.page==='overview')){
          kcSetMode('scheduled',view!=='scheduled');return;
        }
        kcLoad();
        kcScheduleStatus();
        if(kc.manual.targetLoading||kc.manual.targetError)kcManualTargets();
        kcManualSchedule();
        kcBatchSchedule();
      }
    }
    document.querySelectorAll('[data-ads-section]').forEach(button=>button.addEventListener('click',()=>activateAdsSection(button.dataset.adsSection)));
    function kcPage(name,persist=true){kc.page=['history','profiles'].includes(name)?name:'overview';kcRoot.querySelectorAll('[data-kc-page]').forEach(node=>node.hidden=node.dataset.kcPage!==kc.page);if(persist){const url=new URL(location.href);if(kc.page==='overview')url.searchParams.delete('cleaner_view');else url.searchParams.set('cleaner_view',kc.page);history.replaceState({},'',url);}if(kc.page==='history')kcLoadHistory();if(kc.page==='profiles')kcRenderProfiles();if(kc.page==='overview'&&kcMode==='scheduled')kcScheduledLoad();}
    let kcMode='manual',kcScheduledTimer=null,kcScheduledLoading=false;
    let kcScheduleStatusAt=0,kcScheduleStatusLoading=false;
    async function kcScheduleStatus(force=false){if(kcScheduleStatusLoading||!kcVisible()||!force&&Date.now()-kcScheduleStatusAt<30000)return;kcScheduleStatusLoading=true;try{const data=await kcReadSchedules();const active=data.schedules.filter(row=>row.enabled).map(row=>row.time);kcText('schedule-label',(active.length?'Расписание: '+active.join(', ')+' · '+data.timezone:'Расписание выключено')+kcOnboardingLabel(data));kcScheduleStatusAt=Date.now();}catch(_){kcText('schedule-label','Статус расписания недоступен');}finally{kcScheduleStatusLoading=false;}}
    // Share only the request in flight. A later refresh always gets fresh data.
    let kcSchedulesRead=null;
    function kcOnboardingReport(title,auto,number=kcBatchNumber){
      if(auto&&(auto.connected||auto.waiting||auto.review||auto.awaiting_minus?.length)){
        const panel=kcMake('details','kc-note');
        const lines=['Подключено автоматически '+number(auto.connected),'Ждут показов или расхода '+number(auto.waiting),
          'Нужна проверка '+number(auto.review)];
        if(auto.awaiting_minus?.length)lines.push('Ждут списка минус-фраз '+number(auto.awaiting_minus.length));
        panel.append(kcMake('summary','',lines.join(' · ')));
        const reasons={
          waiting_activity:'пока нет подтверждённых показов или расхода',statistics_unavailable:'статистика WB недоступна',
          not_single_search:'нужны ручной CPM, только поиск и один артикул',duplicate_sku:'несколько активных CPM по одному артикулу',
          daily_policy_inactive:'нет действующего разрешения',dispatch_authority_revoked:'проверьте разрешение и справочник',
          catalog_group_mismatch:'вид стекла или рамка расходятся с карточкой WB',
          catalog_group_unknown:'в справочнике не определена группа стекла',
          catalog_stale:'устарел справочник',catalog_unavailable:'артикул не найден или неоднозначен',target_changed:'изменилась кампания',
          prior_work:'есть история работы без действующего разрешения',profile_conflict:'проверьте профиль товара',
          current_card_drift:'изменилась карточка WB',time_limit:'проверка перенесена на следующий запуск',
          permission_conflict:'разрешение требует проверки',daily_permission_lost:'допуск утрачен до записи, пара пропущена'
        };
        const add=(key,reason)=>{
          const [campaign,sku]=key.split(':');
          panel.append(kcMake('div','','Кампания '+campaign+' · артикул '+sku+' · '+reason));
        };
        for(const key of auto.targets||[])add(key,'подключена');
        for(const [key,reason] of Object.entries(auto.issues||{}))add(key,reasons[reason]||'проверьте данные кампании и товара ('+reason+')');
        for(const key of auto.awaiting_minus||[])add(key,'WB не вернул список минус-фраз. Запись заблокирована.');
        title.append(panel);
      }
    }
    function kcOnboardingLabel(settings){
      const state=settings.onboarding_status;
      if(!state)return '';
      return ' · Автоподключение CPM '+({both:'вручную и по расписанию',daily:'только по расписанию',off:'выключено',unknown:'не удалось проверить'}[state]||'неизвестно');
    }
    function kcReadSchedules(){
      if(!kcSchedulesRead)kcSchedulesRead=kcGet('/daily-schedules').finally(()=>{kcSchedulesRead=null;});
      return kcSchedulesRead;
    }
    function kcSetMode(mode,persist=true){
      kcMode=mode==='scheduled'?'scheduled':'manual';
      kcNode('manual-mode').hidden=kcMode!=='manual';
      kcNode('scheduled-mode').hidden=kcMode!=='scheduled';
      kcNode('refresh').hidden=kcMode==='scheduled';
      kcRoot.querySelectorAll('[data-kc-mode-tab]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.kcModeTab===kcMode)));
      if(persist){
        const url=new URL(window.location.href);
        if(kcMode==='scheduled')url.searchParams.set('cleaner_view','scheduled');
        else url.searchParams.delete('cleaner_view');
        history.replaceState({},'',url);
      }
      if(kcMode==='scheduled'){
        clearTimeout(kc.timer);clearTimeout(kc.manual.timer);clearTimeout(kc.batch.timer);clearTimeout(kc.manual.targetTimer);
        if(kcNode('message').textContent===kcSummaryError)kcMessage('');
        kcScheduledLoad();
      }else{
        clearTimeout(kcScheduledTimer);
        kc.stale=true;kcRender();kcLoad();kcScheduleStatus(true);
        if(kc.manual.targetLoading||kc.manual.targetError)kcManualTargets();
      }
    }
    function kcScheduledDate(value,options={}){if(!value)return '—';const date=new Date(value);return Number.isNaN(date.valueOf())?'—':new Intl.DateTimeFormat('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',...options}).format(date);}
    function kcScheduledStatus(item){
      if(item.wait_reason&&kcWaitNotes[item.wait_reason])return {text:item.wait_reason==='resource_wait'?'Ожидает ресурсов':'Ожидает допуска',tone:'warning'};
      const proven=item.summary_available===true&&item.failed_count===0&&item.held_count===0&&item.unknown_pairs===0;
      if(item.state==='partial'&&proven&&item.deferred_count>0)return {text:'Завершено с замечанием',tone:'warning'};
      if(item.state==='complete'&&proven&&item.deferred_count===0)return {text:'Завершено',tone:'success'};
      if(item.state==='complete')return {text:'Завершено · требуется проверка',tone:'warning'};
      const text=item.state==='deployment_blocked'&&item.reason?.startsWith('Ожидает повторной')?'Ожидает повторной попытки':kcBatchStatus(item.state);
      return {text,tone:['partial','failed','attention_required'].includes(item.state)||item.unknown_pairs>0||item.failed_count>0||item.held_count>0?'warning':'neutral'};
    }
    async function kcScheduledDetail(item,box){
      box.replaceChildren(kcMake('p','kc-note','Загружаем пары…'));
      try{
        const batch=await kcGet('/manual-batches/'+encodeURIComponent(item.batch_id));
        box.replaceChildren();
        const number=value=>value==null?'—':new Intl.NumberFormat('ru-RU').format(value);
        box.append(kcMake('p','kc-note','Обычные возвраты из исключений, подтверждённые WB: '+number(item.confirmed_returned)+'. Удаление архивных фраз показано отдельно в таблице.'));
        const pairs=[...batch.items].sort((a,b)=>Number(!!(b.error||b.review_required||b.deferred_count))-Number(!!(a.error||a.review_required||a.deferred_count)));
        for(const pair of pairs){
          const row=kcMake('article','kc-history-item');
          row.append(kcMake('strong','',kcBatchTarget(pair)),kcMake('p','kc-note',kcBatchStatus(pair.state)+' · ключей '+number(pair.checked_total)+' · исключено '+number(pair.confirmed_excluded)+' · возвращено '+number(pair.returned)));
          if(pair.error)row.append(kcMake('p','kc-note',kcReason(pair.error)));
          const button=kcButton('Ключи пары',async()=>{
            button.disabled=true;
            try{
              const detail=await kcGet('/manual-batches/'+encodeURIComponent(item.batch_id)+'/items/'+pair.index);
              const child=detail.job||{},run=detail.run||null,list=kcMake('div','');
              kcPhraseTable(list,'scheduled:'+item.batch_id+':'+pair.index,child.scan_decisions,run&&run.phrases,!!child.write_run_id);
              button.after(list);button.hidden=true;
            }catch(error){button.after(kcMake('p','kc-note',error.message||'Не удалось загрузить подробности.'));}
            finally{button.disabled=false;}
          });
          row.append(button);box.append(row);
        }
      }catch(error){box.replaceChildren(kcMake('p','kc-note',error.message||'Не удалось загрузить детали группы.'));}
    }
    async function kcScheduledLoad(){
      clearTimeout(kcScheduledTimer);
      if(!kcVisible()||kcMode!=='scheduled'||kcScheduledLoading)return;
      kcScheduledLoading=true;
      const list=kcNode('scheduled-history');
      let needsRefresh=true;
      try{
        kcReadSchedules().then(settings=>{
          const active=settings.schedules.filter(row=>row.enabled).map(row=>row.time).join(', ');
          kcText('scheduled-state',(active?'Включено: '+active+' · '+settings.timezone+(settings.pause_reason?' · '+settings.pause_reason:''):'Расписание выключено. Время по умолчанию: 03:45 · '+settings.timezone)+kcOnboardingLabel(settings));
        }).catch(()=>kcText('scheduled-state','Статус расписания недоступен.'));
        const result=await kcGet('/daily-schedules/history?view=list');
        list.replaceChildren();
        kcText('scheduled-timezone','Даты и время запусков — по часовому поясу браузера: '+Intl.DateTimeFormat().resolvedOptions().timeZone+'.');
        const number=value=>value==null?'—':new Intl.NumberFormat('ru-RU').format(value);
        if(!result.items.length){list.append(kcMake('p','kc-note kc-empty','Запусков по расписанию пока нет.'));}
        else{
          const wrap=kcMake('div','kc-result-table-wrap'),table=kcMake('table','kc-result-table kc-daily-table');
          const head=kcMake('thead',''),headRow=kcMake('tr','');
          for(const title of ['Запуск / статус','Кампании','Ключи','Исключено','Убран архив','Отложено','Подробнее'])headRow.append(kcMake('th','',title));
          head.append(headRow);table.append(head);
          const body=kcMake('tbody','');
          for(const item of result.items){
            const row=kcMake('tr','');
            const status=kcScheduledStatus(item),started=item.started_at||item.due_at;
            const title=kcMake('td','');
            title.append(kcMake('strong','',kcScheduledDate(started,{year:'numeric',hour:undefined,minute:undefined})));
            const timeOptions={day:undefined,month:undefined};
            const timing=item.started_at?kcScheduledDate(item.started_at,timeOptions):'План: '+kcScheduledDate(item.due_at,timeOptions);
            const sameDay=item.finished_at&&new Date(started).toDateString()===new Date(item.finished_at).toDateString();
            title.append(kcMake('div','kc-note',timing+(item.finished_at?'–'+kcScheduledDate(item.finished_at,sameDay?timeOptions:{}):'')));
            const statusNode=kcMake('div','kc-status',status.text);statusNode.dataset.tone=status.tone;title.append(statusNode);
            if(item.wait_reason&&kcWaitNotes[item.wait_reason])title.append(kcMake('div','kc-note',kcWaitNotes[item.wait_reason]));
            if(item.reason)title.append(kcMake('div','kc-note',item.reason));
            const issues=[];
            if(item.failed_count>0)issues.push('Ошибок: '+number(item.failed_count));
            if(item.held_count>0)issues.push('Приостановлено: '+number(item.held_count));
            if(item.unknown_pairs>0)issues.push('Неполные данные по парам: '+number(item.unknown_pairs));
            if(item.summary_available!==true)issues.push('Подтверждённый итог пока недоступен');
            if(issues.length)title.append(kcMake('div','kc-note',issues.join(' · ')));
            kcOnboardingReport(title,item.details?.onboarding,number);
            if(item.details?.next_retry_at)title.append(kcMake('div','kc-note','Следующая попытка: '+kcScheduledDate(item.details.next_retry_at)));
            row.append(title);
            const metric=(value,note,warning=false)=>{
              const cell=kcMake('td','kc-daily-metric'),amount=kcMake('span',warning?'kc-daily-value kc-daily-wait':'kc-daily-value',value);
              cell.append(amount,kcMake('div','kc-note',note));row.append(cell);
            };
            metric(number(item.completed_campaigns)+' / '+number(item.discovered_campaigns),'завершено / найдено · проверено '+number(item.checked_campaigns));
            metric(number(item.checked_keys),'проверено');
            metric(number(item.confirmed_excluded),item.confirmed_excluded==null?'нет данных':'WB подтвердил');
            metric(number(item.archived_retired),item.archived_retired==null?'нет данных':'WB подтвердил');
            metric(number(item.deferred_count),item.deferred_count==null?'нет данных':item.deferred_count>0?'ждут статистики':'нет отложенных',item.deferred_count>0);
            const action=kcMake('td',''),expand=kcButton('Подробнее',()=>{
              detailRow.hidden=!detailRow.hidden;
              expand.textContent=detailRow.hidden?'Подробнее':'Свернуть';
              expand.setAttribute('aria-expanded',String(!detailRow.hidden));
              if(!detailRow.hidden&&!detailBody.dataset.loaded){detailBody.dataset.loaded='1';kcScheduledDetail(item,detailBody);}
            });
            expand.setAttribute('aria-expanded','false');
            expand.disabled=!item.batch_id||!['queued','running','retry_wait','complete','partial','failed','attention_required'].includes(item.state);
            action.append(expand);row.append(action);body.append(row);
            const detailRow=kcMake('tr',''),detailCell=kcMake('td',''),detailBody=kcMake('div','');
            detailCell.colSpan=7;detailRow.className='kc-daily-details';detailCell.append(detailBody);detailRow.append(detailCell);detailRow.hidden=true;body.append(detailRow);
          }
          table.append(body);wrap.append(table);list.append(wrap);
        }
        needsRefresh=result.items.some(item=>['deployment_blocked','start_wait','pending','catalog_wait','queued','running','retry_wait','attention_required'].includes(item.state));
      }catch(error){
        const message=error.status===403?'Нет доступа к истории чисток.':error.status===401?'Сессия закончилась. Войдите заново.':
          list.querySelector('table')?'Не удалось обновить историю. Показан предыдущий список.':'Не удалось загрузить историю чисток.';
        kcText('scheduled-timezone',message);
      }
      finally{kcScheduledLoading=false;if(needsRefresh&&kcVisible()&&kcMode==='scheduled')kcScheduledTimer=setTimeout(kcScheduledLoad,10000);}
    }
    kcRoot.querySelectorAll('[data-kc-mode-tab]').forEach(button=>button.addEventListener('click',()=>kcSetMode(button.dataset.kcModeTab)));
    kcNode('scheduled-refresh').addEventListener('click',kcScheduledLoad);
    function kcRender(){const data=kc.summary;const settings=data&&data.settings;const last=data&&data.last_scan;const counts=last&&last.summary||{};const editable=kcEdit();
      const manualReady=!!(settings&&settings.baseline_ready&&!settings.enabled&&data.registry_ready!==false);kcText('enabled-label',kc.batch.job&&kc.batch.job.state==='attention_required'?'Требуется продолжить ручную чистку':kcManualActive()||kcBatchBusy()?'Выполняется ручная чистка':manualReady&&kcManualNewReady()?'Запуск вручную':'Ручной запуск пока недоступен');kcNode('summary').hidden=!!(kc.manual.job||kc.batch.job);
      kcManualRender();kcBatchRender();
      kcText('last-date','Последняя проверка · '+kcDate(last&&(last.scan_finished_at||last.started_at||last.created_at)));let status=last?(kcStates[last.state]||'Статус требует проверки'):'Ещё не запускалось';let tone=last&&last.state==='complete'?'success':last&&['partial','failed'].includes(last.state)?'warning':'neutral';
      if(data&&(data.rejected_item_count||data.execution_blocked_count)){status='Не выполнено';tone='warning';}else if(data&&data.requires_review_count){status='Требует разбора';tone='warning';}else if(data&&(data.unresolved_count>0)){status='Проверяем результат WB';tone='warning';}else if(data&&data.current_work){status=data.current_work.kind==='manual_apply'?'Применяем решение владельца':(kcStates[data.current_work.state]||'Проверка идёт');tone='neutral';}else if(data&&data.queued.length){status=!settings.enabled?'Ручная проверка подготовлена':data.queued[0].kind==='manual_apply'?'Решение владельца ожидает обработки':'Проверка в очереди';tone='neutral';}
      if(kc.stale){status='Данные недоступны';tone='warning';}else if(data&&data.errors.length&&tone==='success'){status='Требуется внимание';tone='warning';}
      kcText('status',status);kcNode('status').dataset.tone=tone;kcText('checked',counts.checked_total==null?counts.new_checked:counts.checked_total);const confirmed=data&&data.confirmed||{};kcText('excluded',(confirmed.automatic||0)+(confirmed.manual||0)+(confirmed.pilot||0));kcText('pending',data&&data.pending_count);kcText('review-count',data&&data.pending_count);
      const alerts=[];if(data){const config=data.configuration;if(!config.configured)alerts.push('Чистка ещё не настроена на сервере.');else{if(data.registry_ready===false)alerts.push(kcReason('registry_upgrade_required'));if(!config.owner_configured)alerts.push('На сервере не назначен владелец чистки.');else if(!config.can_edit)alerts.push('Изменения доступны только назначенному владельцу.');if(!config.generation_matches)alerts.push('Работа приостановлена до проверки восстановления.');if(!settings.baseline_ready)alerts.push('Исходная база ещё не сверена. Авточистка выключена.');if(!manualReady&&settings.restore_hold)alerts.push('Изменения приостановлены до проверки готовности.');}
        if(!data.transport_enabled&&!manualReady)alerts.push('Режим проверки: изменения в WB ещё не подключены.');if(data.rejected_item_count)alerts.push('Не выполнено: WB не принял изменение списка исключений. Ключей: '+data.rejected_item_count+'. Чистка кампании приостановлена.');if(data.execution_blocked_count)alerts.push('Не выполнено: '+data.execution_blocked_count+' ключей есть в списке WB, но не подтверждены свежей статистикой.');if(data.requires_review_count)alerts.push('Требует разбора: '+data.requires_review_count+' результатов операций. Чистка этих кампаний приостановлена.');if(data.unresolved_count)alerts.push('Есть изменения с неподтверждённым результатом WB: '+data.unresolved_count+'. Проверка результата продолжится после выключения.');if(data.target_holds&&!data.rejected_item_count&&!data.requires_review_count)alerts.push('Есть кампании, для которых чистка приостановлена: '+data.target_holds+'.');if(data.profile_required_count)alerts.push('Нужна настройка товаров: '+data.profile_required_count+'. Откройте «Профили товаров».');data.errors.forEach(reason=>alerts.push(kcReason(reason)));if(counts.unread_pairs)alerts.push('Остались непроверенные пары кампании и товара: '+counts.unread_pairs+'.');if(counts.dry_run&&counts.would_exclude)alerts.push('Найдено кандидатов на исключение: '+counts.would_exclude+'. Это не подтверждённые исключения.');if(confirmed.manual)alerts.push('По решениям владельца подтверждено исключений: '+confirmed.manual+'.');if(confirmed.returned)alerts.push('WB подтвердил возврат ключей из исключений: '+confirmed.returned+'.');if(confirmed.pilot)alerts.push('Подтверждено после ручного запуска: '+confirmed.pilot+'.');if(confirmed.late_automatic||confirmed.late_manual||confirmed.late_pilot||confirmed.late_returned)alerts.push('Подтверждено после завершения проверок: автоматически '+(confirmed.late_automatic||0)+', по решениям владельца '+(confirmed.late_manual||0)+', вручную '+(confirmed.late_pilot||0)+', возвращено '+(confirmed.late_returned||0)+'.');
        if(data.coverage)kcText('coverage',data.coverage);}
      kcNode('alerts').replaceChildren(...[...new Set(alerts)].map(text=>kcMake('div','',text)));kcNode('recover').hidden=!kc.pending;kcNode('recover').disabled=kc.busy;kcNode('recover').textContent=kc.pending&&kc.pending.path==='/manual-batches'?'Проверить приём':'Проверить сохранение';
      kcNode('review-batch-note').hidden=!kcBatchBusy();kcNode('controversial-export').hidden=!editable;kcRenderReviews();if(kc.page==='profiles')kcRenderProfiles();kcRenderProfileAccess();
    }
    function kcRenderReviews(){const list=kcNode('reviews');list.replaceChildren();if(!kc.summary||!kc.summary.configuration.configured){list.append(kcMake('p','kc-note kc-empty','Список вопросов станет доступен после настройки.'));return;}if(!kc.reviews.length){const box=kcMake('div','kc-empty');box.append(kcMake('h3','',kc.summary.pending_count===0?'Все вопросы разобраны':'Не удалось загрузить вопросы'),kcMake('p','kc-note',kc.summary.pending_count===0?'Новые спорные запросы появятся здесь.':'Обновите данные, чтобы продолжить разбор.'));list.append(box);}
      kc.reviews.forEach(item=>{const row=kcMake('article','kc-row');row.dataset.kcReview=item.review_id;const content=kcMake('div','');content.append(kcMake('p','kc-query',item.query),kcMake('p','kc-note kc-product',item.product_title));const details=kcMake('details','kc-note');details.append(kcMake('summary','','Кампаний: '+item.campaign_count));(item.targets||[]).forEach(target=>details.append(kcMake('p','','Кампания '+target.advert_id+(target.observed_state==='excluded'?' · уже в исключениях':''))));content.append(details,kcMake('p','kc-note kc-reason',kcReason(item.reason)));const actions=kcMake('div','kc-actions');if(!item.profile_ready){actions.append(kcButton('Настроить товар',()=>{kcPage('profiles');kcOpenProfile(item.nm_id);}));}else{actions.append(kcButton('Оставить',()=>kcDecide(item,'allow'),!kcEdit()||kcBatchBusy()));const exclude=kcButton('Исключить',()=>kcDecide(item,'exclude'),!kcEdit()||kcBatchBusy()||!kc.summary.settings.baseline_ready);exclude.classList.add('kc-exclude');actions.append(exclude);}row.append(content,actions);list.append(row);});kcNode('reviews-more').hidden=!kc.reviewCursor;kcNode('reviews-more').disabled=kc.loading;}
    const kcSummaryError='Не удалось обновить данные.';
    let kcSummaryRead, kcProfileCanEdit=false;
    function kcProfileEditable(){return kcProfileCanEdit&&!kc.profile?.revisionConflict&&kcEdit();}
    function kcRenderProfileAccess(){
      const disabled=!kcProfileEditable();
      kcNode('profile-save').disabled=disabled;
      kcNode('profile-versions').querySelectorAll('button').forEach(button=>{button.disabled=disabled;});
    }
    function kcReadSummary(){
      if(!kcSummaryRead)kcSummaryRead=kcGet('/summary').then(summary=>{
        kcProfileCanEdit=summary.configuration?.can_edit===true;
        kcRenderProfileAccess();
        return summary;
      }).finally(()=>{kcSummaryRead=null;});
      return kcSummaryRead;
    }
    async function kcLoad(more=false){if(kc.loading||kcMode==='scheduled'&&!kc.pending)return;kc.loading=true;clearTimeout(kc.timer);try{const summary=await kcReadSummary();if(kcMode==='scheduled'&&!kc.pending)return;let reviews={items:[],next_cursor:null};if(summary.configuration.configured)reviews=await kcGet('/reviews'+(more&&kc.reviewCursor?'?cursor='+encodeURIComponent(kc.reviewCursor):''));kc.summary=summary;kc.stale=false;if(kcNode('message').textContent===kcSummaryError)kcMessage('');kc.reviews=more?kc.reviews.concat(reviews.items):reviews.items;kc.reviewCursor=reviews.next_cursor;
        kc.storageKey='wb-keyword-cleaner-command:'+summary.configuration.command_scope;if(!kc.pending&&summary.configuration.command_scope){try{kc.pending=JSON.parse(sessionStorage.getItem(kc.storageKey)||'null');if(kc.pending&&kc.pending.path==='/manual-batches')kc.batch.submitState=kc.pending.checks>=6?'waiting':'checking';}catch(_){kcMessage('Не удалось прочитать сохранённую команду.');}}
        kc.manual.storageKey=summary.configuration.command_scope?'wb-keyword-cleaner-manual-job:'+summary.configuration.command_scope:null;
        kc.batch.storageKey=summary.configuration.command_scope?'wb-keyword-cleaner-batch-job:'+summary.configuration.command_scope:null;
        kc.batch.rejectionKey=summary.configuration.command_scope?'wb-keyword-cleaner-batch-rejection:'+summary.configuration.command_scope:null;
        if(!kc.pending&&kc.batch.rejectionKey&&kc.batch.submitState!=='accepted')try{const rejection=JSON.parse(sessionStorage.getItem(kc.batch.rejectionKey)||'null');if(rejection&&typeof rejection.reason==='string'){if(summary.last_manual_batch?.batch_id===rejection.previous_batch_id){kc.batch.submitState='rejected';kc.batch.submitError=rejection.reason;}else{sessionStorage.removeItem(kc.batch.rejectionKey);if(kc.batch.submitState==='rejected'){kc.batch.submitState=null;kc.batch.submitError=null;}}}}catch(_){}
        kc.batch.selectionKey=summary.configuration.command_scope?'wb-keyword-cleaner-batch-selection:'+summary.configuration.command_scope:null;
        if(!kc.batch.selectionInitialized&&kc.batch.selectionKey){try{const saved=JSON.parse(sessionStorage.getItem(kc.batch.selectionKey)||'null');const keys=Array.isArray(saved)?saved:saved?.keys;if(Array.isArray(keys)){kc.batch.selection=new Set(keys);kc.batch.allActive=saved.allActive===true;kc.batch.pausedKeys=new Set(Array.isArray(saved.paused)?saved.paused:[]);kc.batch.selectionInitialized=true;}}catch(_){kcMessage('Не удалось прочитать выбор пар.');}}
        if(!kc.batch.job&&kc.batch.storageKey){try{const saved=JSON.parse(sessionStorage.getItem(kc.batch.storageKey)||'null');if(saved&&saved.batch_id){kc.batch.job={batch_id:saved.batch_id,state:'queued'};kc.batch.startedAt=saved.started_at||Date.now();}}catch(_){kcMessage('Не удалось прочитать сохранённую массовую чистку.');}}
        if(!kc.manual.job&&kc.manual.storageKey){try{const saved=JSON.parse(sessionStorage.getItem(kc.manual.storageKey)||'null');if(saved&&saved.job_id&&!(kc.pending&&kc.pending.path==='/manual-clean'&&saved.job_id!==kc.pending.request_id)){kc.manual.job={job_id:saved.job_id,state:'queued',stage:'fetching'};kc.manual.startedAt=saved.started_at||Date.now();kc.manual.targetIdentity=saved.target||null;}}catch(_){kcMessage('Не удалось прочитать сохранённую проверку.');}}
        if(summary.last_manual_job&&!(kc.pending&&kc.pending.path==='/manual-clean'&&summary.last_manual_job.job_id!==kc.pending.request_id)){
          const current=kc.manual.job,remote=summary.last_manual_job,changed=!!(current&&current.job_id!==remote.job_id);
          if(changed){kc.manual.run=null;kc.manual.targetTouched=false;if(kc.manual.targetIdentity&&(kc.manual.targetIdentity.advert_id!==remote.advert_id||kc.manual.targetIdentity.nm_id!==remote.nm_id))kc.manual.targetIdentity=null;kc.manual.startedAt=Date.parse(remote.created_at||remote.updated_at)||Date.now();}
          if(!current||changed||!current.updated_at||new Date(remote.updated_at||0)>=new Date(current.updated_at)){kc.manual.job=remote;if(!kc.manual.startedAt)kc.manual.startedAt=Date.parse(remote.created_at||remote.updated_at)||Date.now();kcManualSave();}
          if(kcManualTerminal.has(kc.manual.job.state))kcManualLoadRun();
        }
        if(summary.last_manual_batch){const remote=summary.last_manual_batch,current=kc.batch.job;if(!current||current.batch_id!==remote.batch_id){kc.batch.job=remote;kc.batch.startedAt=Date.parse(remote.created_at||remote.updated_at)||Date.now();kc.batch.details.clear();kc.batch.expanded=null;kc.batch.page=0;kcBatchSave();}if(!kc.batch.job.items||new Date(remote.updated_at||0)>new Date(kc.batch.job.updated_at||0))kcBatchPoll();}
        if(kcMode==='manual'&&!kc.manual.targets&&!kc.manual.targetError)kcManualTargets();
      }catch(error){kc.stale=true;if(kcMode!=='scheduled')kcMessage(error.status===403?'Нет доступа к чистке ключей.':error.status===401?'Сессия закончилась. Войдите заново.':kcSummaryError);}finally{kc.loading=false;kcRender();kcSchedule();kcManualSchedule();kcBatchSchedule();}if(kc.pending&&!kc.busy)await kcRecover();}
    function kcSchedule(){clearTimeout(kc.timer);if(kcMode==='scheduled'||!kcVisible())return;const data=kc.summary;const active=data&&(data.current_work||data.queued.length||data.unresolved_count);if(active||kc.stale){kc.timer=setTimeout(()=>kcLoad(),kc.delay);kc.delay=Math.min(30000,Math.round(kc.delay*1.6));}else kc.delay=1500;}
    function kcClearPending(){if(kc.storageKey)sessionStorage.removeItem(kc.storageKey);kc.pending=null;}
    function kcShowReceipt(result){if(!result||!OperatorAcceptance.acceptedOperation(result.acceptance))return;let box=kcRoot.querySelector('[data-kc-operation-receipt]');if(!box){box=kcMake('div','');box.dataset.kcOperationReceipt='';kcRoot.append(box);}OperatorAcceptance.renderReceipt(box,result.acceptance,{onClose:()=>box.replaceChildren()});}
    function kcOutcome(result){if(!kc.pending||!OperatorAcceptance.acceptedOperation(result.acceptance)||result.acceptance.operation_id!=='cleaner-request:'+kc.pending.request_id)throw new Error('Квитанция пока не подтверждена. Проверяем тот же запрос без новой отправки.');kcShowReceipt(result);let text='Изменения сохранены.';if(kc.pending&&(kc.pending.path==='/manual-batches'||kc.pending.path==='/manual-clean'&&result.batch_id&&!result.job_id)){kcBatchAdopt(result);text='';}else if(kc.pending&&kc.pending.path==='/manual-clean'){kcManualAdopt(result);text='';}else if(kc.pending&&kc.pending.path.endsWith('/recheck')){if(kc.batch.job&&kc.batch.job.state==='attention_required'){kcBatchPoll();}else{kc.manual.run=null;kcManualAdopt({...kc.manual.job,...result,can_recheck:false});}text='Уточняем ту же операцию и продолжаем пару только после проверки отправки.';}else if(kc.pending&&kc.pending.path==='/runs')text=result.reused?'Проверка уже ожидает обработки.':'Проверка принята. Она появится в истории.';else if(kc.pending&&kc.pending.path.includes('/decision'))text=result.run_id?'Решение сохранено. Исключение ожидает обработки; результат WB ещё не подтверждён.':'Решение сохранено.';if(result.execution_blocked&&result.execution_blocked.length)text+=' Не выполнено: ключ пока не подтверждён свежей статистикой WB.';if(result.already_excluded&&result.already_excluded.length)text+=' Ключ уже в исключениях. Возврат не выполнялся.';if(result.admitted_operations)text+=' Проверка ранее отправленных изменений продолжится.';kcMessage(text);kc.pending.onAccepted?.();}
    async function kcCommand(path,body,onAccepted,onRevisionConflict){if(!kcEdit())return null;kc.busy=true;kc.pending={path,request_id:crypto.randomUUID()};kcRender();try{if(!kc.storageKey)throw new Error('Данные ещё не загружены.');sessionStorage.setItem(kc.storageKey,JSON.stringify(kc.pending));}catch(_){kc.pending=null;kc.busy=false;kcRender();kcMessage('Браузер не может сохранить команду для восстановления. Освободите доступ к хранилищу и повторите действие.');return null;}
      // This view callback belongs to the current page. Only the command ID and path survive a reload.
      kc.pending.onAccepted=onAccepted;
      if(path==='/manual-clean'){if(kc.batch.rejectionKey)try{sessionStorage.removeItem(kc.batch.rejectionKey);}catch(_){}kc.batch.submitState=null;kc.batch.submitError=null;}
      let result=null;try{const {response,body:payload}=await kcFetch(kcBase+path,{method:'POST',credentials:'same-origin',headers:{Accept:'application/json','Content-Type':'application/json','X-WB-Keyword-Cleaner-CSRF':'1'},body:JSON.stringify({...body,request_id:kc.pending.request_id})});if(!response.ok){if(response.status>=500){if(path==='/manual-clean'&&response.status===503&&payload.definitively_not_accepted===true&&payload.request_id===kc.pending.request_id&&['manual_worker_unavailable','registry_upgrade_required','storage_rolled_back'].includes(payload.code)){kcClearPending();kcMessage('Запуск не принят: '+(payload.error||'Исполнитель временно недоступен.')+' Попробуйте снова.');}else throw new Error('Неопределённый ответ');}else{kcClearPending();if(response.status===409&&payload.code==='revision_conflict'&&onRevisionConflict)onRevisionConflict();else kcMessage(response.status===409?(payload.code==='manual_batch_active'?'Сначала завершите текущую массовую чистку или уточните результат WB.':'Данные уже изменились или действие сейчас недоступно. Список обновлён; проверьте его перед новым решением.'):payload.error||'Команда не принята.');}}else{kcOutcome(payload);result=payload;kcClearPending();}}
      catch(_){kcMessage('Ответ не получен. Проверяем сохранение команды; повторная отправка не выполняется.');}
      finally{kc.busy=false;kc.delay=1500;await kcLoad();kcRender();}return result;}
    async function kcRecover(manual=false){if(!kc.pending||kc.busy)return;if(kc.pending.path==='/manual-batches'){if(!manual&&(kc.pending.checks>=6||kc.batch.submitState==='waiting'))return;await kcBatchDrive('get',manual);return;}kc.busy=true;kcRender();try{const result=await kcGet('/requests/'+encodeURIComponent(kc.pending.request_id));kcOutcome(result);kcClearPending();kc.busy=false;await kcLoad();if(kc.page==='history')await kcLoadHistory();}catch(error){kcMessage(error.status===404?'Сохранение команды пока не найдено. Проверьте результат ещё раз; новая команда заблокирована до выяснения.':'Не удалось проверить сохранение. Используйте «Проверить сохранение».');}finally{kc.busy=false;kcRender();}}
    async function kcDecide(item,decision){await kcCommand('/reviews/'+encodeURIComponent(item.review_id)+'/decision',{expected_revision:item.revision,decision});}
    async function kcLoadHistory(more=false){try{const result=await kcGet('/history'+(more&&kc.historyCursor?'?cursor='+kc.historyCursor:''));kc.history=more?kc.history.concat(result.items):result.items;kc.historyCursor=result.next_cursor;const list=kcNode('history');list.replaceChildren();if(!kc.history.length)list.append(kcMake('p','kc-note kc-empty','История пока пуста.'));const labels={settings:'Настройки сохранены',baseline_import:'Исходная база загружена',self_service_requested:'Ручная чистка запущена',self_service_stage:'Этап ручной чистки',self_service_finished:'Итог ручной чистки',run_queued:'Задание принято',run_finished:'Проверка завершена',owner_decision:'Решение владельца',profile_draft:'Создана версия профиля',profile_activated:'Профиль активирован',candidate_cancelled:'Неотправленное изменение отменено',rules_activated:'Обновлены правила',candidate_prepared:'Подготовлено изменение списка исключений',dispatch_admitted:'Изменение допущено к отправке',write_response:'Ответ WB получен',write_rejected:'Не выполнено',execution_blocked:'Не выполнено',readback_result:'Результат WB проверен',late_confirmation:'Позднее подтверждение WB',readback_deferred:'Проверка результата отложена',readback_requires_review:'Требует разбора',admission_hold:'Запись приостановлена',already_excluded:'Ключ уже исключён',run_claimed:'Исполнитель принял задание',worker_recovered:'Работа возобновлена',external_state_drift:'Список исключений изменился',dry_run_manual_candidates:'Решение подготовлено без записи',partial_snapshot_preview:'Предварительная проверка доступных ключей'};kc.history.forEach(item=>{const entry=kcMake('article','kc-history-item');const facts=item.facts||{};entry.append(kcMake('strong','',labels[item.kind]||'Событие обработки'),kcMake('p','kc-note',kcDate(item.created_at)));let detail='';if(item.kind==='settings')detail=(facts.enabled?'Авточистка включена':'Авточистка выключена')+' · '+facts.schedule_time+' · Екатеринбург';else if(item.kind==='owner_decision')detail=(facts.decision==='allow'?'Оставить':'Исключить')+(facts.execution_blocked&&facts.execution_blocked.length?' · Не выполнено: ключ пока не подтверждён свежей статистикой WB.':'')+(facts.already_excluded&&facts.already_excluded.length?' · Ключ уже находился в исключениях WB на момент решения.':'');else if(['readback_result','late_confirmation'].includes(item.kind))detail='Подтверждено автоматически: '+(facts.confirmed_automatic||0)+' · по решению владельца: '+(facts.confirmed_manual||0)+(facts.confirmed_pilot!=null?' · при ручном запуске: '+facts.confirmed_pilot:'')+(facts.returned?' · возвращено из исключений: '+facts.returned:'')+(facts.missing?' · ещё не подтверждено: '+facts.missing:'')+((facts.missing_old||facts.extra)?' · Список изменился, дальнейшие записи приостановлены.':'');else if(item.kind==='readback_deferred'||item.kind==='admission_hold')detail=kcReason(facts.reason);else if(item.kind==='write_response')detail=facts.outcome==='validation_rejected'?'Не выполнено: WB отклонил изменение списка исключений; проверяем сохранённый список.':'Получен ответ; изменение списка исключений подтверждается отдельным чтением.';else if(item.kind==='write_rejected')detail='WB отклонил изменение списка исключений. Чистка этой кампании приостановлена.';else if(item.kind==='execution_blocked')detail='Ключ есть в списке WB, но не подтверждён свежей статистикой.';else if(item.kind==='readback_requires_review')detail='Результат не удалось подтвердить. Чистка этой кампании приостановлена.';else if(item.kind==='partial_snapshot_preview')detail='Доступно ключей: '+(facts.queries||[]).length+' · полный список исключений WB неизвестен; запись заблокирована.';else if(item.kind==='run_finished')detail='Первичный итог: '+(kcStates[facts.state]||'требует проверки');else if(item.kind==='self_service_requested')detail='Кампания '+facts.advert_id+' · товар WB '+facts.nm_id;else if(item.kind==='self_service_stage')detail=(kcManualHistoryState[facts.state]||'Состояние уточняется')+' · '+(kcManualStages[facts.stage]||'Этап уточняется')+' · кампания '+facts.advert_id+' · товар WB '+facts.nm_id;else if(item.kind==='self_service_finished')detail=(kcManualHistoryState[facts.state]||'Результат уточняется')+' · кампания '+facts.advert_id+' · товар WB '+facts.nm_id;else if(facts.kind)detail=facts.kind==='manual_apply'?'Применение решения владельца':'Проверка новых ключей';else if(facts.nm_id)detail='Товар WB '+facts.nm_id+(facts.version!=null?' · версия '+facts.version:'');if(detail)entry.append(kcMake('p','kc-note',detail));if(item.run_id)entry.append(kcButton('Результат',()=>kcRunDetail(item.run_id)));list.append(entry);});kcNode('history-more').hidden=!kc.historyCursor;}catch(_){kcMessage('Не удалось загрузить историю.');}}
    async function kcRunDetail(id){try{const result=await kcGet('/runs/'+encodeURIComponent(id));const list=kcNode('run-detail'),effective=result.effective_state||result.state;list.replaceChildren();list.append(kcMake('h3','','Результат · '+(kcStates[effective]||'Требуется внимание')));if(result.state!==effective)list.append(kcMake('p','kc-note','Первичный итог: '+(kcStates[result.state]||'требует проверки')+'. Результат WB уточнён повторным чтением.'));if(result.settlement&&(result.settlement.confirmed_automatic||result.settlement.confirmed_manual||result.settlement.confirmed_pilot||result.settlement.returned))list.append(kcMake('p','kc-note','После завершения подтверждено: автоматически '+(result.settlement.confirmed_automatic||0)+' · по решению владельца '+(result.settlement.confirmed_manual||0)+' · при ручном запуске '+(result.settlement.confirmed_pilot||0)+' · возвращено из исключений '+(result.settlement.returned||0)));if(result.reason&&effective!=='complete')list.append(kcMake('p','kc-alert',kcReason(result.reason)));
      const phrases=Array.isArray(result.phrases)?result.phrases:[],operations=Array.isArray(result.write_operations)?result.write_operations:[];if(result.kind==='manual_apply'||phrases.length||operations.length){const targets=new Set([...phrases.map(item=>item.target),...operations.map(item=>item.target)].filter(Boolean));targets.forEach(target=>{const [advert,nm]=target.split(':');list.append(kcMake('p','kc-note','Кампания '+advert+' · товар WB '+nm));});const items=phrases.length?phrases:operations.flatMap(operation=>(operation.items||[]).map(item=>({...item,target:operation.target})));for(const [label,rows] of [['WB подтвердил исключение',items.filter(item=>item.state==='confirmed'&&item.confirmed_at&&item.action!=='return')],['WB подтвердил возврат',items.filter(item=>item.state==='confirmed'&&item.confirmed_at&&item.action==='return')],['Изменения не выполнены или требуют разбора',items.filter(item=>['requires_review','rejected','failed','not_submitted'].includes(item.state))],['Ожидают подтверждения WB',items.filter(item=>!(item.state==='confirmed'&&item.confirmed_at)&&!['requires_review','rejected','failed','not_submitted'].includes(item.state))]]){const group=kcManualRows(label,rows);if(group)list.append(group);}if(!items.length)list.append(kcMake('p','kc-note','Подробности операций пока недоступны.'));}
      else{(result.targets||[]).forEach(target=>{let metadata={};try{metadata=JSON.parse(target.metadata);}catch(_){}const row=kcMake('article','kc-history-item');row.append(kcMake('strong','','Товар WB '+metadata.nm_id+' · кампания '+metadata.advert_id),kcMake('p','kc-note',target.state==='done'?'Доступные ключи проверены':kcReason(target.reason)),kcMake('p','kc-note','Наблюдение · '+kcDate(target.observed_at)));list.append(row);});if(!(result.targets||[]).length)list.append(kcMake('p','kc-note','Обработанных кампаний пока нет.'));}(result.partial_previews||[]).forEach(preview=>{const [advert,nm]=preview.target.split(':');list.append(kcMake('p','kc-alert','Кампания '+advert+' · товар WB '+nm+' · '+kcReason(preview.reason)));kcPhraseTable(list,'run:'+id+':'+preview.target,preview.queries,[],false);});list.scrollIntoView({block:'start'});}catch(_){kcMessage('Не удалось загрузить результат проверки.');}}
    function kcRenderProfiles(){const list=kcNode('profiles');list.replaceChildren();const profiles=kc.summary&&kc.summary.profiles||[];if(!profiles.length)list.append(kcMake('p','kc-note kc-empty','Профилей пока нет. Укажите артикул WB для настройки.'));profiles.forEach(profile=>{const row=kcMake('div','kc-row');const text=kcMake('div','');text.append(kcMake('p','kc-query',profile.title),kcMake('p','kc-note',profile.ready?'Подтверждено · '+kcDate(profile.verified_at)+' · '+profile.source:'Нужна настройка товара'));row.append(text,kcButton('Открыть',()=>kcOpenProfile(profile.nm_id)));list.append(row);});}
    let kcProfileRead=0;
    function kcProfileCommand(profile,action,body){
      const form=kcNode('profile-form');
      if(!kcProfileEditable()||kc.profile!==profile||form.hidden||form.getAttribute('aria-busy')==='true')return;
      const read=kcProfileRead;
      const stillSelected=()=>read===kcProfileRead&&kc.profile===profile;
      return kcCommand('/profiles/'+profile.nm_id+'/'+action,{...body,expected_revision:profile.revision},()=>{
        if(stillSelected())kcOpenProfile(profile.nm_id);
      },()=>{
        kcMessage('Профиль товара '+profile.nm_id+' изменился. Команда отклонена.');
        if(!stillSelected())return;
        profile.revisionConflict=action==='activate'?'Проверьте выбранную версию '+body.version+' перед активацией.':'Сверьте введённые данные перед сохранением новой версии.';
        kcRenderProfileAccess();
        kcOpenProfile(profile.nm_id);
      });
    }
    async function kcOpenProfile(nm){
      const read=++kcProfileRead,form=kcNode('profile-form');
      const errorMessage='Не удалось открыть профиль товара. Попробуйте ещё раз.';
      form.setAttribute('aria-busy','true');
      if(String(kc.profile?.nm_id)!==String(nm))form.hidden=true;
      try{
        const [profile,summary]=await Promise.all([
          kcGet('/profiles/'+encodeURIComponent(nm)),
          kc.summary&&!kc.stale?kc.summary:kcReadSummary()
        ]);
        if(read!==kcProfileRead)return;
        if(String(profile.nm_id)!==String(nm))throw new Error('wrong profile');
        if(!Array.isArray(summary.models)||!summary.models.length)throw new Error('missing model catalog');
        if(kcNode('message').textContent===errorMessage)kcMessage('');
        const sameProduct=kc.profile?.nm_id===profile.nm_id;
        const conflict=sameProduct&&kc.profile.revisionConflict;
        if(conflict&&!(Number.isSafeInteger(profile.revision)&&profile.revision>kc.profile.revision))throw new Error('profile revision not current');
        if(sameProduct&&kc.profile.revision===profile.revision){
          form.hidden=false;
          return;
        }
        if(!conflict){
          const current=profile.versions.find(v=>v.version===profile.active_version)||profile.versions[0]||{};
          const models=kcNode('profile-models');
          models.replaceChildren(...summary.models.map(model=>{
            const option=kcMake('option','',model.replace('promax','Pro Max').replace('pro','Pro'));
            option.value=model;option.selected=(current.models||[]).includes(model);
            return option;
          }));
          kcText('profile-title','Товар WB '+profile.nm_id);
          kcNode('profile-kind').value=current.kind||'clean';
          kcNode('profile-frame').value=current.frame||'black';
          kcNode('profile-source').value=current.source||'';
          kcNode('profile-date').value=current.verified_at?current.verified_at.slice(0,10):new Date().toISOString().slice(0,10);
        }
        const versions=kcNode('profile-versions');
        versions.replaceChildren();
        profile.versions.forEach(version=>{
          const entry=kcMake('div','kc-version');
          entry.append(kcMake('strong','','Версия '+version.version+(version.version===profile.active_version?' · действует':' · не активна')),kcMake('p','kc-note',version.source+' · '+kcDate(version.verified_at)));
          if(conflict){
            const kind=Array.from(kcNode('profile-kind').options).find(option=>option.value===version.kind)?.textContent;
            entry.append(kcMake('p','kc-note',[version.models.join(', '),kind,version.frame==='black'?'С чёрной рамкой':'Без чёрной рамки'].join(' · ')));
          }
          if(version.version!==profile.active_version)entry.append(kcButton('Активировать версию',()=>kcProfileCommand(profile,'activate',{version:version.version}),!kcProfileEditable()));
          versions.append(entry);
        });
        kc.profile=profile;
        kcRenderProfileAccess();
        form.hidden=false;
        if(conflict)kcMessage('Команда отклонена. Список версий товара '+profile.nm_id+' обновлён. '+conflict);
      }catch(_){
        if(read===kcProfileRead)kcMessage(String(kc.profile?.nm_id)===String(nm)&&kc.profile.revisionConflict
          ?'Команда отклонена. Не удалось обновить версии товара '+nm+'. Ввод сохранён. Нажмите «Открыть профиль».':errorMessage);
      }
      finally{if(read===kcProfileRead)form.setAttribute('aria-busy','false');}
    }
    kcNode('profile-form').addEventListener('submit',async event=>{event.preventDefault();if(!kc.profile)return;const profile={category:'phone_screen_glass',models:Array.from(kcNode('profile-models').selectedOptions).map(o=>o.value),kind:kcNode('profile-kind').value,frame:kcNode('profile-frame').value,source:kcNode('profile-source').value.trim(),verified_at:kcNode('profile-date').value+'T00:00:00Z'};await kcProfileCommand(kc.profile,'versions',{profile});});
    kcNode('profile-find').addEventListener('submit',event=>{event.preventDefault();kcOpenProfile(kcNode('profile-number').value);});
    kcNode('manual-advert').addEventListener('change',()=>{kc.manual.targetTouched=true;kcNode('manual-nm').value='';kcManualRender();});kcNode('manual-nm').addEventListener('change',()=>{kc.manual.targetTouched=true;kcManualRender();});
    kcNode('run').addEventListener('click',kcManualStart);kcNode('batch-open').addEventListener('click',kcBatchOpen);kcNode('batch-close').addEventListener('click',kcBatchClose);kcNode('batch-cancel').addEventListener('click',kcBatchClose);kcNode('batch-start').addEventListener('click',kcBatchStart);
    kcNode('history-open').addEventListener('click',()=>kcPage('history'));kcNode('profiles-open').addEventListener('click',()=>kcPage('profiles'));kcRoot.querySelectorAll('[data-kc-back]').forEach(button=>button.addEventListener('click',()=>kcPage('overview')));kcNode('reviews-more').addEventListener('click',()=>kcLoad(true));kcNode('history-more').addEventListener('click',()=>kcLoadHistory(true));kcNode('recover').addEventListener('click',()=>kcRecover(true));kcNode('batch-recover').addEventListener('click',()=>kcRecover(true));kcNode('refresh').addEventListener('click',()=>{kcManualTargets(true);if(kc.manual.job)kcManualPoll();if(kc.batch.job)kcBatchPoll();if(kcNode('batch-dialog').open)kcBatchEligibility(true);kcLoad();});
    document.addEventListener('visibilitychange',()=>{if(document.hidden){clearTimeout(kcScheduledTimer);clearTimeout(kc.timer);clearTimeout(kc.manual.timer);clearTimeout(kc.manual.targetTimer);clearTimeout(kc.batch.timer);clearTimeout(kc.batch.eligibilityTimer);}else if(kcVisible()){if(kcMode==='scheduled'){kcScheduledLoad();return;}kcLoad();kcManualPoll();kcBatchPoll();if(kc.manual.targetLoading||kc.manual.targetError)kcManualTargets();}});
