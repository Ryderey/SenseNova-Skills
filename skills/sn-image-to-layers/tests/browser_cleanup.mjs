import { spawnSync as defaultSpawnSync } from 'node:child_process';

function observedExit(chrome) {
  if (!chrome) return null;
  if (chrome.exitCode !== null && chrome.exitCode !== undefined) {
    return { code: chrome.exitCode, signal: chrome.signalCode ?? null };
  }
  if (chrome.signalCode !== null && chrome.signalCode !== undefined) {
    return { code: null, signal: chrome.signalCode };
  }
  return null;
}

export async function closeBrowserProcess(chrome, options = {}) {
  const platform = options.platform ?? process.platform;
  const spawnSync = options.spawnSync ?? defaultSpawnSync;
  const wait = options.wait ?? (ms => new Promise(resolve => setTimeout(resolve, ms)));
  const now = options.now ?? Date.now;
  const timeoutMs = options.timeoutMs ?? 5000;
  const pollMs = options.pollMs ?? 50;
  let exitInfo = observedExit(chrome);
  if (exitInfo) {
    return {
      ok: true, browser_exited: true, already_exited: true, taskkill_status: null,
      browser_exit_code: exitInfo.code, browser_signal: exitInfo.signal,
    };
  }
  let eventExit = null;
  const onExit = (code, signal) => { if (!eventExit) eventExit = { code, signal }; };
  if (typeof chrome.once === 'function') chrome.once('exit', onExit);
  let taskkillStatus = null;
  let taskkillError = null;
  if (platform === 'win32') {
    let result = null;
    try {
      result = spawnSync('taskkill', ['/PID', String(chrome.pid), '/T', '/F']);
    } catch (err) {
      taskkillError = err;
    }
    if (result) {
      taskkillStatus = Number.isInteger(result.status) ? result.status : null;
      if (result.error) taskkillError = result.error;
    }
    if (taskkillError || taskkillStatus !== 0) {
      try { chrome.kill(); } catch {}
    }
  } else {
    try { chrome.kill('SIGKILL'); } catch {}
  }
  const deadline = now() + timeoutMs;
  while (!(exitInfo = observedExit(chrome) || eventExit) && now() < deadline) {
    await wait(pollMs);
  }
  exitInfo = observedExit(chrome) || eventExit;
  if (!exitInfo) {
    const detail = taskkillError ? `; taskkill failed: ${taskkillError.message || String(taskkillError)}` : '';
    return {
      ok: false, browser_exited: false, already_exited: false, taskkill_status: taskkillStatus,
      error: `browser process ${chrome.pid} did not exit after close${detail}`,
    };
  }
  if (platform === 'win32' && (taskkillError || taskkillStatus !== 0)) {
    const detail = taskkillError
      ? (taskkillError.message || String(taskkillError))
      : `taskkill returned status ${taskkillStatus}`;
    return {
      ok: false, browser_exited: true, already_exited: false, taskkill_status: taskkillStatus,
      browser_exit_code: exitInfo.code, browser_signal: exitInfo.signal,
      error: `${detail}; browser exited but its process tree could not be confirmed`,
    };
  }
  return {
    ok: true, browser_exited: true, already_exited: false, taskkill_status: taskkillStatus,
    browser_exit_code: exitInfo.code, browser_signal: exitInfo.signal,
  };
}
