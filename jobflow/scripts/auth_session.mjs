const authSites = {
  boss: {
    url: "https://www.zhipin.com/web/geek/jobs",
    login: "https://www.zhipin.com/web/user/?ka=header-login",
    signedIn: '[ka="header-username"],.nav-figure .user-name,.nav-figure a[href*="/web/geek/my-resume"]',
  },
  xhs: {
    url: "https://www.xiaohongshu.com/explore",
    signedIn: '.user.side-bar-component a[href*="/user/profile/"],a[href*="/user/profile/"].user-info,.side-bar .user a[href*="/user/profile/"]',
  },
  shixiseng: {
    url: "https://www.shixiseng.com/",
    signedIn: 'header a[href*="/user/resume"],.header-user .user-name,.user-menu a[href*="/logout"]',
  },
  portal: {
    signedIn: '[aria-label*="account" i],[aria-label*="个人中心"],.user-avatar,.account-avatar,.user-menu,.account-menu,header [class*="avatar" i]',
    portal: true,
  },
};
const mailGuides = { "163": "https://mail.163.com/", "126": "https://mail.126.com/", qq: "https://wx.mail.qq.com/" };
const platformSpaces = {
  boss: ["jobflow-boss-collect"],
  xhs: ["jobflow-xhs-collect"],
  shixiseng: ["jobflow-shixiseng-collect"],
  portal: ["jobflow-portal-inspect", "jobflow-portal-collect"],
};

async function positiveLogin(page, selector) {
  return evaluatePage(page, (selector) => {
    const visible = (node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden";
    const controls = 'a,button,[role=button],[role=menuitem]';
    return (selector && [...document.querySelectorAll(selector)].some(visible)) ||
      [...document.querySelectorAll(controls)].some((node) =>
        visible(node) && /^(退出登录|退出帐号|退出账号|注销|登出|log out|sign out)$/i.test(
          (node.getAttribute("aria-label") || node.innerText || "").trim()
        ));
  }, selector);
}

async function inspectLogin(page, site, target) {
  try {
    const receipt = await page.goto(webUrl(target).href, { waitUntil: "domcontentloaded", timeout: 20000 });
    if (receipt?.dialog) return { logged_in: null, status: "paused_risk", detail: "浏览器显示了意外弹窗", url: target };
    const deadline = Date.now() + 3500;
    do {
      const blockers = await detectRiskOrAuth(page);
      const url = await page.url();
      if (blockers.blocked) {
        return { logged_in: blockers.status === "auth_expired" ? false : null, status: blockers.status, url, detail: blockers.reason };
      }
      if (await positiveLogin(page, site.signedIn)) {
        return { logged_in: true, status: "ready", url, detail: "已确认登录" };
      }
      if (site.portal && (await evaluatePage(page, portalControls)).hasForm) {
        return { logged_in: true, status: "ready", url, detail: "已检测到网申表单" };
      }
      await sleep(350);
    } while (Date.now() < deadline);
    const url = await page.url();
    const blockers = await detectRiskOrAuth(page);
    if (blockers.blocked) {
      return { logged_in: blockers.status === "auth_expired" ? false : null,
        status: blockers.status, url, detail: blockers.reason };
    }
    if (site.portal) {
      const current = webUrl(url);
      const expected = webUrl(target);
      const route = (address) => (address.pathname + address.hash).replace(/\/$/, "");
      if (current.origin === expected.origin && route(current) === route(expected) ||
          allowedPortalUrl(expected, current) && /\/apply(?:[/?#]|$)/i.test(route(current))) {
        return { logged_in: true, status: "ready", url, detail: "网申页面未显示登录要求" };
      }
    }
    return { logged_in: null, status: "unknown", url, detail: "未检测到明确的已登录信号" };
  } catch {
    return { logged_in: null, status: "unknown", url: target, detail: "页面加载或登录态检测失败" };
  }
}

async function namedControl(page, pattern, action = "read") {
  return evaluatePage(page, ({ pattern, action }) => {
    const re = new RegExp(pattern);
    const visible = (node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden";
    const nodes = [...document.querySelectorAll('a,button,[role=button],[role=tab],[role=menuitem],li,[title],[aria-label]')].filter(
      (node) => visible(node) && [node.innerText, node.title, node.getAttribute("aria-label")]
        .some((text) => text && re.test(text.trim()))
    );
    const unique = nodes.filter((node) => !nodes.some((other) => other !== node && node.contains(other)));
    if (unique.length !== 1) return "";
    const node = unique[0];
    if (action === "href") return node.closest("a[href]")?.href || "";
    const parts = [];
    for (let el = node; el !== document.body; el = el.parentElement) {
      parts.unshift(el.localName + ":nth-child(" + ([...el.parentElement.children].indexOf(el) + 1) + ")");
    }
    return "body > " + parts.join(" > ");
  }, { pattern, action });
}

async function openLoginPage(page, site, target, state) {
  if (state.status !== "unknown") return;
  const login = await namedControl(page, "^(登录|登录/注册|登录 / 注册|立即登录|Sign in|Log in)$");
  const href = await namedControl(page, "^(登录|登录/注册|登录 / 注册|立即登录|Sign in|Log in)$", "href");
  if (href && new URL(href).origin === new URL(target).origin) {
    await page.goto(href, { waitUntil: "domcontentloaded", timeout: 15000 });
  } else if (site.login) {
    await page.goto(site.login, { waitUntil: "domcontentloaded", timeout: 15000 });
  } else if (login && !href) {
    await clickPage(page, login, { label: "打开登录入口" });
  }
}

async function greetingSetting(page, turnOff = false) {
  return evaluatePage(page, (turnOff) => {
    const labelPattern = /^(启用招呼语|自动打招呼|沟通时自动发送(?:打招呼语)?|默认打招呼)$/;
    const selector = 'input[type=checkbox],[role=switch],.ui-switch,.el-switch,.switch';
    const visible = (node) => node.getClientRects().length && getComputedStyle(node).visibility !== "hidden";
    const matchesLabel = (text) => labelPattern.test((text || "").replace(/\s+/g, " ").trim().replace(/[：:]$/, ""));
    const controls = [...document.querySelectorAll(selector)].filter((node) =>
      visible(node) || (node.matches("input[type=checkbox]") && node.closest(".ui-switch,.el-switch,.switch") &&
        visible(node.closest(".ui-switch,.el-switch,.switch")))
    );
    const matched = controls.filter((node) =>
      [node.getAttribute("aria-label"), node.title, node.innerText, node.parentElement?.innerText,
        ...[...(node.labels || [])].map((label) => label.innerText),
        ...(node.getAttribute("aria-labelledby") || "").split(/\s+/).map((id) => document.getElementById(id)?.innerText),
        ...[...(node.parentElement?.children || [])].filter((child) => child !== node).map((child) => child.innerText),
      ].some(matchesLabel)
    );
    const unique = matched.filter((node) => !matched.some((other) => other !== node && other.contains(node)));
    if (unique.length !== 1) return null;
    const wrapper = unique[0];
    const inputs = [...wrapper.querySelectorAll("input[type=checkbox]")];
    if (inputs.length > 1) return null;
    const input = wrapper.matches("input[type=checkbox]") ? wrapper : inputs[0];
    const aria = wrapper.getAttribute("aria-checked");
    const checked = input ? input.checked : aria === "true" || aria === "false" ? aria === "true"
      : wrapper.matches(".ui-switch") ? wrapper.classList.contains("ui-switch-checked")
      : wrapper.matches(".el-switch") ? wrapper.classList.contains("is-checked") : null;
    if (turnOff && checked === true) {
      if (input?.disabled || wrapper.getAttribute("aria-disabled") === "true" || wrapper.matches(".is-disabled,.ui-switch-disabled")) return null;
      if (input && visible(input)) input.click();
      else wrapper.click();
    }
    return checked;
  }, turnOff);
}

async function disableGreeting(page) {
  const manual = { auto_greeting_disabled: null, auto_greeting_action: "manual_check_needed" };
  try {
    await navigate(page, "https://www.zhipin.com/web/geek/notify-set?type=greetSet");
    const deadline = Date.now() + 4500;
    do {
      await checkPage(page);
      const checked = await greetingSetting(page);
      if (checked === false) return { auto_greeting_disabled: true, auto_greeting_action: "already_disabled" };
      if (checked === true) {
        if (await greetingSetting(page, true) !== true) return manual;
        for (let attempt = 0; attempt < 8; attempt++) {
          await sleep(350);
          await checkPage(page);
          if (await greetingSetting(page) === false) {
            return { auto_greeting_disabled: true, auto_greeting_action: "disabled" };
          }
        }
        return manual;
      }
      await sleep(350);
    } while (Date.now() < deadline);
  } catch (error) {
    if (error instanceof BrowserPause) throw error;
  }
  return manual;
}

async function cleanHandedOffSpaces(platforms) {
  const names = new Set(platforms.flatMap((platform) => platformSpaces[platform]));
  for (const entry of await taskSpaces()) {
    if (names.has(entry.name) && entry.ownership === "agentDelegatedToUser") {
      const task = await takeOverTaskSpace(entry.id || entry.name);
      await finishTask(task, { keep: [] });
    }
  }
}

async function showMailGuide(config, task, result) {
  const url = mailGuides[config.provider];
  if (!url) throw new Error("该邮箱服务商没有内置网页授权入口");
  const page = await getWorkPage(task);
  await page.goto(url, { waitUntil: "domcontentloaded", timeout: 20000 });
  if (config.provider !== "qq") {
    try {
      const main = await evaluatePage(page, () => /(?:^|[#/])(?:main|folder)(?:[/?#]|$)/i.test(location.hash + location.pathname) ||
        /收件箱/.test(document.body?.innerText || "") && /写信/.test(document.body?.innerText || ""));
      if (main && !(await detectRiskOrAuth(page)).blocked) {
        const settings = await namedControl(page, "^设置$");
        if (settings) {
          await clickPage(page, settings, { label: "打开网易邮箱设置" });
          await sleep(400);
          const entry = await namedControl(page, "POP3\\s*[/／]\\s*SMTP|SMTP\\s*[/／]\\s*IMAP|IMAP\\s*[/／]\\s*SMTP");
          if (entry) await clickPage(page, entry, { label: "打开客户端授权设置" });
        }
      }
    } catch {
      // The inbox layout can vary. Leave the page available for manual navigation.
    }
  }
  const reason = "请完成网页邮箱登录并获取 16 位客户端授权码，再粘贴回本地工作台「连接与授权」窗口";
  const handedOff = await handOffToUser(task, page, reason, config);
  Object.assign(result, { status: handedOff ? "handoff_waiting" : "auth_expired", provider: config.provider, url });
  return { handedOff };
}

const authConfig = await loadConfig();
const authSpace = authConfig.action === "check" ? "jobflow-auth-check"
  : authConfig.action === "open_mail_guide" ? "jobflow-mail-auth" : "jobflow-auth";
const authResult = { status: "success", space_name: authSpace };
await finishRun(authSpace, authResult, async (config, task) => {
  if (config.action === "open_mail_guide") return showMailGuide(config, task, authResult);
  if (!["check", "prepare", "resume"].includes(config.action)) throw new Error("未知授权操作");
  const platforms = config.platforms || [];
  authResult.platforms = {};
  if (config.action === "resume" && config.unattended !== true) await cleanHandedOffSpaces(platforms);
  const probe = config.action === "check" && platforms.length ? await getWorkPage(task) : null;

  const waiting = [];
  for (const platform of platforms) {
    const site = authSites[platform];
    if (!site) throw new Error("未知授权平台");
    const target = platform === "portal" ? config.portal_url : site.url;
    const page = probe || await getWorkPage(task);
    const state = await inspectLogin(page, site, target);
    authResult.platforms[platform] = state;
    if (probe) continue;
    if (state.logged_in !== true) {
      if (config.action === "prepare" && config.unattended !== true) {
        await openLoginPage(page, site, target, state).catch(() => {});
        state.url = await page.url();
      }
      waiting.push({ platform, page, state });
    } else if (platform === "boss" && config.disable_boss_auto_greeting !== false) {
      try {
        Object.assign(state, await disableGreeting(page));
      } catch (error) {
        if (!(error instanceof BrowserPause)) throw error;
        Object.assign(state, {
          logged_in: error.status === "auth_expired" ? false : null,
          status: error.status, detail: error.message, url: await page.url(),
          auto_greeting_disabled: null, auto_greeting_action: "manual_check_needed",
        });
        waiting.push({ platform, page, state });
      }
    }
  }
  if (waiting.length) {
    authResult.waiting_platforms = waiting.map(({ platform }) => platform);
    if (config.unattended === true) {
      const blocked = waiting.find(({ state }) => state.status === "paused_risk") || waiting[0];
      const error = new BrowserPause(blocked.state.status === "paused_risk" ? "paused_risk" : "auth_expired", blocked.state.detail);
      error.page = blocked.page;
      throw error;
    }
    for (const { platform, page, state } of waiting) {
      if (platform === "portal" && state.status !== "paused_risk") {
        await prefillPortalPhone(page, config.phone, config.portal_url).catch(() => {});
      }
    }
    await handOffToUser(task, waiting[0].page, "请在浏览器中完成登录或安全验证，再回到 JobFlow 复检", config);
    authResult.status = config.action === "resume" ? "still_needs_login" : "handoff_waiting";
    return { handedOff: true };
  }
}, { isolated: authConfig.action === "check" });
