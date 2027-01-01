const passport = 'https://passport.sfacg.com/Ajax/GetLoginInfo.ashx';
const permission = {
  permissions: ['cookies'],
  origins: ['https://sfacg.com/*', 'https://passport.sfacg.com/*'],
};
const button = document.getElementById('import');
const status = document.getElementById('status');
let origin;

function setStatus(message, isError = false) {
  status.textContent = message;
  status.dataset.error = isError;
}

async function post(path, body) {
  const response = await fetch(new URL(path, origin), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    redirect: 'error',
    credentials: 'omit',
    cache: 'no-store',
    signal: AbortSignal.timeout(20000),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || '本机下载器未接受导入请求。');
  return result;
}

async function init() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const url = new URL(tab?.url || 'about:blank');
    if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || url.pathname !== '/' ||
        url.username || url.password || !url.port) {
      throw new Error();
    }
    origin = url.origin;
    button.disabled = false;
  } catch {
    setStatus('请先在 Edge 打开本机下载器首页，再点击扩展。');
  }
}

button.addEventListener('click', async (event) => {
  if (!origin || !event.isTrusted) return;
  button.disabled = true;
  setStatus('正在连接本机下载器…');
  try {
    if (!await chrome.permissions.request(permission)) {
      setStatus('尚未授权访问菠萝包登录。');
      return;
    }
    const pair = await post('/api/settings/edge/pair', {});
    if (pair.protocol !== 'sfacg-edge-v1' || !/^[A-Za-z0-9_-]{43}$/.test(pair.ticket)) {
      throw new Error('当前页面不是兼容的菠萝包下载器。');
    }

    const values = new Map();
    for (const item of await chrome.cookies.getAll({ url: passport })) {
      if (!values.has(item.name)) values.set(item.name, item.value);
    }
    if (!values.size) {
      setStatus('当前 Edge 还没有菠萝包登录，请先在官网登录。', true);
      return;
    }
    const cookie = [...values].map(([name, value]) => `${name}=${value}`).join('; ');
    setStatus('正在验证菠萝包登录…');
    const result = await post('/api/settings/edge/import', { ticket: pair.ticket, cookie });
    setStatus(result.message || '登录已导入，返回下载器即可使用。');
  } catch (error) {
    setStatus(error instanceof TypeError || error instanceof SyntaxError || error.name === 'TimeoutError'
      ? '无法连接本机下载器，请确认当前页面是已启动的下载器首页。'
      : error.message || '导入失败。', true);
  } finally {
    button.disabled = false;
  }
});

init();
