(() => {
  const $ = id => document.getElementById(id);
  const size = bytes => Number.isFinite(bytes) ? `${(bytes / 1024 ** 3).toFixed(2)} GiB` : '不明';
  const date = value => value ? new Date(value).toLocaleString() : '不明';
  async function request(url, method = 'GET', data) {
    const r = await fetch(url, {method, headers: {'Content-Type': 'application/json'}, body: data === undefined ? undefined : JSON.stringify(data)});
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
      cell(tr, volume.available ? '利用可能' : volume.error || (volume.free_inodes === 0 ? 'inode不足' : '空き容量不足'));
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
  function report(data) {
    if (!data.items) return;
    $('gc-summary').textContent = `${data.dry_run ? 'Dry Run' : 'GC'}: 候補 ${data.candidate_count} 件 / ${size(data.candidate_bytes)}、検出 ${data.items.length} 件 / ${size(data.total_bytes)}、解放 ${size(data.released_bytes)}（${date(data.scanned_at)}）`;
    $('gc-reasons').textContent = Object.entries(data.excluded_reasons || {}).map(([reason, count]) => `${reason}: ${count}`).join(' / ');
    if (data.discovery_errors?.length) $('gc-reasons').textContent += ` / 調査できなかったパス: ${data.discovery_errors.length} 件`;
    $('gc-items').replaceChildren();
    for (const item of data.items) {
      const tr = document.createElement('tr');
      cell(tr, `${item.path} / ${(item.task_ids || []).join(', ')}`);
      cell(tr, size(item.bytes));
      cell(tr, date(item.last_used_at));
      cell(tr, item.deleted ? '削除済み' : item.candidate ? '削除候補' : item.reasons.join(', '));
      $('gc-items').append(tr);
    }
  }
  async function refresh(loadSettings = false) {
    const [state, capacity] = await Promise.all([request('/api/artifact-gc'), request('/api/storage')]);
    storage(capacity);
    if (loadSettings) {
      $('gc-days').value = state.settings.retention_days;
      $('gc-delete').checked = state.settings.auto_delete;
    }
    $('gc-run').disabled = !state.settings.auto_delete || state.running;
    $('gc-dry-run').disabled = state.running;
    if (state.running) $('gc-message').textContent = 'GC調査を実行中です。更新すると進捗を確認できます。';
    $('gc-history').replaceChildren();
    for (const run of state.history) {
      const button = document.createElement('button');
      button.textContent = `#${run.id} ${date(run.started_at)} / ${run.dry_run ? 'Dry Run' : '削除'} / ${run.trigger} / ${run.status} / 解放 ${size(run.released_bytes)}`;
      button.addEventListener('click', () => report(run.report));
      const line = document.createElement('p');
      line.append(button);
      $('gc-history').append(line);
    }
    const latest = state.history.find(run => run.report.items);
    if (latest) report(latest.report);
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
    $('gc-message').textContent = '調査中…';
    try {
      const data = await request('/api/artifact-gc/run', 'POST', {dry_run});
      $('gc-message').textContent = '完了しました。';
      await refresh();
      report(data);
    } finally { await refresh(); }
  }
  $('gc-dry-run').addEventListener('click', () => action(() => run(true)));
  $('gc-run').addEventListener('click', () => action(() => run(false)));
  $('gc-refresh').addEventListener('click', () => action(() => refresh()));
  action(() => refresh(true));
})();
