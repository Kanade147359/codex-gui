(() => {
  const $ = id => document.getElementById(id);
  const size = bytes => Number.isFinite(bytes) ? `${(bytes / 1024 ** 3).toFixed(2)} GiB` : '不明';
  const date = value => value ? new Date(value).toLocaleString() : '不明';
  async function request(url, method = 'GET', data) {
    const r = await fetch(url, {method, cache: 'no-store', headers: {'Content-Type': 'application/json'}, body: data === undefined ? undefined : JSON.stringify(data)});
    const body = await r.json();
    if (!r.ok) throw new Error(typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail));
    return body;
  }
  function cell(row, text) {
    const node = document.createElement('td');
    node.textContent = text;
    row.append(node);
  }
  function storage(data) {
    $('storage-admission').textContent = data.can_start
      ? `新規タスクを開始できます。容量待ち: ${data.waiting_tasks} 件`
      : `新規タスクは容量回復まで待機します（${data.waiting_tasks} 件）。${data.reason}`;
    $('storage-volumes').replaceChildren();
    for (const volume of data.volumes || []) {
      const tr = document.createElement('tr');
      cell(tr, `${volume.label}: ${volume.path}`);
      cell(tr, size(volume.free_bytes));
      cell(tr, size(volume.required_bytes));
      cell(tr, volume.available ? '利用可能' : volume.error || (volume.free_inodes != null && volume.free_inodes <= 0 ? 'inode不足' : '空き容量不足'));
      $('storage-volumes').append(tr);
    }
    $('storage-system-tmp').textContent = (data.system_temporary || []).map(row => `${row.path}: 空き ${size(row.free_bytes)}`).join(' / ')
      + '。タスクには別の専用TMPDIRを用意します。';
    const cache = data.build_cache || {};
    $('storage-cache-summary').textContent = `${cache.enabled ? '有効' : '無効'} / 各キャッシュの設定上限 ${cache.max_gib ?? '不明'} GiB / ${cache.root || ''}`;
    $('storage-cache-tools').replaceChildren();
    for (const name of ['sccache', 'ccache']) {
      const tool = cache[name] || {};
      const p = document.createElement('p');
      const reasons = {not_installed: '未インストール', disabled: '無効', ready: '利用可能',
        user_configured: '既存の設定を使用', user_cargo_wrapper: '既存のRustラッパーを使用',
        user_incremental_configuration: '既存のインクリメンタルビルド設定を優先',
        requires_sccache_0_20_client_side: 'sccache 0.20以降が必要',
        'requires_sccache_0.20_client_side': 'sccache 0.20以降が必要',
        managed_socket_path_too_long: '保存先パスが長いため自動設定を省略',
        no_path_compilers: '対象コンパイラが見つかりません'};
      p.textContent = `${name}: ${tool.enabled ? '利用可能' : '自動設定なし'}${tool.reason ? ' — ' + (reasons[tool.reason] || tool.reason) : ''}`;
      $('storage-cache-tools').append(p);
    }
  }
  let selectedRunId = null;
  let selectionSerial = 0;
  let reportSerial = 0;
  let pageOffset = 0;

  function summary(report, runId) {
    selectedRunId = runId;
    selectionSerial++;
    const info = report || {};
    $('gc-summary').textContent = runId == null
      ? '実行済みのGCレポートはありません。'
      : `#${runId} / ${info.dry_run ? 'Dry Run' : 'GC'}: 候補 ${info.candidate_count ?? 0} 件 / ${size(info.candidate_bytes)}、検出 ${info.item_count ?? 0} 件 / ${size(info.total_bytes)}、解放 ${size(info.released_bytes)}（${date(info.scanned_at)}）`;
    if (info.size_complete === false) $('gc-summary').textContent += ' ※ 容量は一部未集計です。';
    if (info.released_bytes_incomplete) $('gc-summary').textContent += ' ※ 解放量は未確定です。';
    $('gc-reasons').textContent = Object.entries(info.excluded_reasons || {}).map(([reason, count]) =>
      reason === 'removed_owner_manual_review'
        ? `所有元の作業ツリーは削除済みです。明細で一時ファイルを確認してください（${count}件、自動削除なし）`
        : `${reason}: ${count}`).join(' / ');
    if (info.discovery_error_count) $('gc-reasons').textContent += ` / 調査できなかったパス: ${info.discovery_error_count} 件`;
    $('gc-item-details').open = false;
    $('gc-items').replaceChildren();
    $('gc-items-status').textContent = '';
    $('gc-items-prev').disabled = true;
    $('gc-items-next').disabled = true;
    pageOffset = 0;
  }

  async function loadItems(offset = 0) {
    if (!$('gc-item-details').open || selectedRunId == null) return;
    const serial = ++selectionSerial;
    const id = selectedRunId;
    const kind = $('gc-items-filter').value;
    const limit = Number($('gc-items-page-size').value);
    $('gc-items').replaceChildren();
    $('gc-items-status').textContent = '明細を取得中…';
    $('gc-items-prev').disabled = true;
    $('gc-items-next').disabled = true;
    try {
      const data = await request(`/api/artifact-gc/runs/${id}/items?offset=${offset}&limit=${limit}&kind=${kind}`);
      if (serial !== selectionSerial || id !== selectedRunId || !$('gc-item-details').open) return;
      const table = $('gc-items');
      table.replaceChildren();
      const fragment = document.createDocumentFragment();
      for (const item of data.items) {
        const tr = document.createElement('tr');
        cell(tr, `${item.path} / ${(item.task_ids || []).join(', ')}`);
        cell(tr, size(item.bytes));
        cell(tr, date(item.last_used_at));
        cell(tr, item.deleted ? '削除済み' : item.candidate ? '削除候補' : (item.reasons || []).join(', '));
        fragment.append(tr);
      }
      table.append(fragment);
      pageOffset = data.offset;
      const end = Math.min(data.offset + data.items.length, data.total);
      $('gc-items-status').textContent = `全 ${data.total} 件中 ${data.total ? data.offset + 1 : 0}–${end} 件`;
      $('gc-items-prev').disabled = data.offset === 0;
      $('gc-items-next').disabled = data.offset + data.limit >= data.total;
    } catch (error) {
      if (serial === selectionSerial) $('gc-items-status').textContent = error.message;
    }
  }

  async function selectHistory(id) {
    const serial = ++reportSerial;
    try {
      const data = await request(`/api/artifact-gc/runs/${id}/summary`);
      if (serial === reportSerial) summary(data.report, id);
    } catch (error) {
      if (serial === reportSerial) $('gc-message').textContent = error.message;
    }
  }

  async function refresh(loadSettings = false) {
    const serial = ++reportSerial;
    const [state, capacity] = await Promise.all([request('/api/artifact-gc/summary'), request('/api/storage')]);
    storage(capacity);
    const observation = state.latest?.report?.last_observation;
    const configured = !state.helper_enabled ? '利用設定なし'
      : state.helper_installed ? '利用設定あり（動作未確認）' : '利用設定あり（配置を確認できません）';
    const source = observation?.helper_failed ? 'ヘルパー呼び出し失敗'
      : observation?.source === 'helper' ? 'ヘルパー応答あり' : '通常権限のみ';
    const result = observation
      ? `#${state.latest.id} の最終観測: ${source}、${observation.unknown ? '不明（削除保留）' : '観測完了'}`
      : '前回の観測記録なし';
    $('gc-helper-status').textContent = `GCプロセスヘルパー: ${configured}。 ${result}`;
    if (loadSettings) {
      $('gc-days').value = state.settings.retention_days;
      $('gc-delete').checked = state.settings.auto_delete;
    }
    $('gc-run').disabled = !state.settings.auto_delete || state.running;
    $('gc-dry-run').disabled = state.running;
    if (state.running) $('gc-message').textContent = 'GC調査を実行中です。下記は前回の結果です。';
    $('gc-history').replaceChildren();
    for (const run of state.history || []) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = `#${run.id} ${date(run.started_at)} / ${run.dry_run ? 'Dry Run' : '削除'} / ${run.trigger} / ${run.status} / 解放 ${size(run.released_bytes)}`;
      button.addEventListener('click', () => selectHistory(run.id));
      const line = document.createElement('p');
      line.append(button);
      $('gc-history').append(line);
    }
    if (serial === reportSerial) summary(state.latest?.report, state.latest?.id ?? null);
  }

  async function action(fn) {
    try { await fn(); } catch (error) { $('gc-message').textContent = error.message; }
  }
  $('gc-settings').addEventListener('submit', event => {
    event.preventDefault();
    action(async () => {
      await request('/api/artifact-gc/settings', 'PUT', {retention_days: Number($('gc-days').value), auto_delete: $('gc-delete').checked});
      $('gc-message').textContent = '設定を保存しました。';
      await refresh();
    });
  });
  async function run(dry_run) {
    $('gc-dry-run').disabled = $('gc-run').disabled = true;
    $('gc-message').textContent = '新しいGC調査を実行中…';
    let completed = null;
    try {
      completed = await request('/api/artifact-gc/run?compact=1', 'POST', {dry_run});
    } finally {
      await refresh();
      if (completed) {
        reportSerial++;
        summary(completed.report, completed.run_id);
        $('gc-message').textContent = `#${completed.run_id} の調査が完了しました。`;
      }
    }
  }
  $('gc-dry-run').addEventListener('click', () => action(() => run(true)));
  $('gc-run').addEventListener('click', () => action(() => run(false)));
  $('gc-refresh').addEventListener('click', () => action(() => refresh()));
  $('gc-item-details').addEventListener('toggle', () => {
    if ($('gc-item-details').open) action(() => loadItems(0));
    else {
      selectionSerial++;
      $('gc-items').replaceChildren();
    }
  });
  $('gc-items-filter').addEventListener('change', () => action(() => loadItems(0)));
  $('gc-items-page-size').addEventListener('change', () => action(() => loadItems(0)));
  $('gc-items-prev').addEventListener('click', () => action(() => loadItems(Math.max(0, pageOffset - Number($('gc-items-page-size').value)))));
  $('gc-items-next').addEventListener('click', () => action(() => loadItems(pageOffset + Number($('gc-items-page-size').value))));
  action(() => refresh(true));
})();
