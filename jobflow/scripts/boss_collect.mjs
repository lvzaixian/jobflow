const cityCodes = {
  全国: "100010000", 北京: "101010100", 上海: "101020100", 天津: "101030100",
  重庆: "101040100", 哈尔滨: "101050100", 沈阳: "101070100", 大连: "101070200",
  济南: "101120100", 青岛: "101120200", 南京: "101190100", 苏州: "101190400",
  无锡: "101190200", 杭州: "101210100", 宁波: "101210400", 合肥: "101220100",
  广州: "101280100", 深圳: "101280600", 珠海: "101280700", 东莞: "101281600",
  佛山: "101280800", 成都: "101270100", 武汉: "101200100", 西安: "101110100",
  长沙: "101250100", 郑州: "101180100", 福州: "101230100", 厦门: "101230200",
};

async function readList(page) {
  return evaluatePage(page, () => {
    const read = (node, selector) => node.querySelector(selector)?.innerText?.trim() || "";
    const rows = [...document.querySelectorAll('a[href*="/job_detail/"],a[href*="encryptJobId="]')].flatMap((link) => {
      if (!link.getClientRects().length) return [];
      const url = new URL(link.href);
      if (!/(^|\.)zhipin\.com$/.test(url.hostname)) return [];
      const id = url.pathname.match(/\/job_detail\/([\w-]+)(?:\.html|\/|$)/)?.[1] ||
        url.searchParams.get("encryptJobId");
      const card = link.closest(".job-card-wrapper,.job-card-box,.job-card-body,li") || link;
      return id ? [{
        id, url: link.href, job_title: read(card, ".job-name,.job-title") || link.innerText.trim(),
        company_name: read(card, ".company-name,.info-company .name,.company-info .name"),
        city: read(card, ".company-location,.job-area,.job-location"),
        salary_text: read(card, ".job-salary,.salary"),
        attendance_terms: read(card, ".tag-list"),
      }] : [];
    });
    const next = [...document.querySelectorAll(".options-pages a,.pagination button,.el-pagination button,a[rel=next]")]
      .find((el) => el.getClientRects().length && !el.disabled &&
        !el.matches(".disabled,.is-disabled,[aria-disabled=true]") &&
        (el.matches('[rel=next],.btn-next') || el.querySelector(".ui-icon-arrow-right") ||
          /^(下一页|next|›|>)$/i.test(el.innerText.trim())));
    let nextSelector = "";
    if (next) {
      nextSelector = "body";
      const parts = [];
      for (let el = next; el && el !== document.body; el = el.parentElement) {
        parts.unshift(el.localName + ":nth-child(" + ([...el.parentElement.children].indexOf(el) + 1) + ")");
      }
      nextSelector += " > " + parts.join(" > ");
    }
    const empty = /暂无(?:相关)?职位|没有找到相关职位|无搜索结果|没有找到符合/.test(document.body.innerText);
    return { rows, nextSelector, empty };
  });
}

async function readDetail(page) {
  return evaluatePage(page, () => {
    const read = (selector) => [...document.querySelectorAll(selector)]
      .find((node) => node.getClientRects().length)?.innerText?.trim() || "";
    return {
      company_name: read(".sider-company a[href*='/gongsi/'],.company-info a[href*='/gongsi/'],.job-boss-info .boss-company,.job-boss-info .company-name,.job-company .company-name,.boss-info-attr"),
      job_title: read(".job-banner h1,.job-detail h1,.job-name"),
      city: read(".job-banner .text-desc .text-city,.job-banner .text-city,.job-banner .job-area"),
      salary_text: read(".job-banner .salary,.job-detail .salary,.job-salary"),
      clean_full_jd: read(".job-detail-section .job-sec-text,.job-sec-text,.job-detail .text,.job-description"),
      hr_active: read(".boss-active-time,.boss-active,.boss-info-attr .active-time,.job-boss-info .active-time"),
      button_text: read(".job-op .btn-startchat,.job-op .btn-chat,.btn-startchat,.btn-chat") ||
        [...document.querySelectorAll("button,a,[role=button]")].find((el) =>
          el.getClientRects().length && /^(立即沟通|继续沟通)$/.test(el.innerText.trim()))?.innerText.trim() || "",
    };
  });
}

const contactedIds = [];
const result = {
  status: "success", records: [], contacted_job_ids: contactedIds, already_contacted_ids: contactedIds,
  pages_checked: 0, details_checked: 0, skipped_prefilter: 0, scopes_run: [], stop_reason: "", error: "",
};

await finishRun("jobflow-boss-collect", result, async (config, task) => {
  const filters = collectorFilters(config);
  const isKnown = collectorKnownKeys(config);
  const cities = config.cities?.length ? config.cities : ["全国"];
  const queries = rotatedQueries(config, cities.flatMap((city) =>
    (config.keywords || []).map((keyword) => ({ city, keyword }))), result);
  result.coverage_complete = false;
  let queriesVisited = 0;
  let queryTruncated = false;
  const seen = new Set();
  const listPage = await getWorkPage(task);
  let detailPage;
  const checkpoint = () => writeCheckpoint(config._checkpoint_path, result);

  async function scan(url, scope, city, maxJobs, maxPages, nextIndex) {
    const feed = scope === "recommendations";
    const quickFeed = feed && config.quick === true;
    const detailsBefore = result.details_checked;
    let progressed = false;
    if (maxPages <= 0 || (!quickFeed && maxJobs <= 0)) return;
    if (!result.scopes_run.includes(scope)) result.scopes_run.push(scope);
    const listed = new Set();
    let idle = 0;
    let next = "";
    let latest = false;
    try {
      for (let round = 0; round < maxPages && (result.details_checked - detailsBefore < maxJobs || quickFeed && round === 0); round++) {
        if (!takeBudget(config, result, "pages")) return;
        if (round === 0) {
          await navigate(listPage, url);
          if (feed && config.quick !== true && /\/web\/geek\/recommend\/?$/.test(new URL(await listPage.url()).pathname) &&
              !(await readList(listPage)).rows.length) {
            await sleep(700, 1100);
            await checkPage(listPage);
            if (!(await readList(listPage)).rows.length) {
              if (!takeBudget(config, result, "pages")) return;
              await navigate(listPage, "https://www.zhipin.com/web/geek/job-recommend");
            }
          }
          if (!feed) latest = await clickListControl(listPage, "^(最新(?:发布)?|发布时间|最新职位|按时间排序)$", "Sort BOSS jobs by latest");
        } else if (!feed && next) {
          await clickObserved(listPage, next, "Open next jobs page");
        } else {
          await scrollList(listPage, ".search-job-result,.job-list-wrapper,.rec-job-list,.recommend-job-list");
        }
        await sleep(700, 1300);
        await checkPage(listPage);
        const listing = await readList(listPage);
        progressed = true;
        if (!feed && round + 1 === maxPages && listing.nextSelector) queryTruncated = true;
        const newOnPage = listing.rows.filter((card) => !listed.has(card.id) && !isKnown(card)).length;
        if (latest && Array.isArray(config.known_keys) && listing.rows.length && newOnPage === 0) return;
        idle = listing.rows.some(({ id }) => !listed.has(id)) ? 0 : idle + 1;
        if (idle >= 2 || listing.empty) break;
        next = listing.nextSelector;
        for (const card of listing.rows) {
          if (result.details_checked - detailsBefore >= maxJobs) {
            if (!feed) queryTruncated = true;
            break;
          }
          if (listed.has(card.id)) continue;
          listed.add(card.id);
          const decision = isKnown(card) ? { skip: true } : shouldSkipCard(card, filters);
          if (decision.skip) {
            result.skipped_prefilter++;
            continue;
          }
          if (seen.has(card.id)) continue;
          if (!takeBudget(config, result, "details")) return;
          seen.add(card.id);
          detailPage ||= await task.newPage();
          try {
            await sleep(750, 1400);
            await navigate(detailPage, card.url);
            await sleep(350, 650);
            await checkPage(detailPage);
            const detail = await readDetail(detailPage);
            if (detail.button_text.includes("继续沟通")) {
              contactedIds.push(card.id);
              await checkpoint();
            }
            const jd = cleanMultilineText(detail.clean_full_jd);
            if (!jd) throw new Error("A BOSS job detail had no readable description");
            result.records.push({
              channel: "boss", source_external_id: card.id, source_url: card.url,
              company_name: detail.company_name || card.company_name,
              job_title: detail.job_title || card.job_title, city: detail.city || card.city || city,
              salary_text: detail.salary_text || card.salary_text, clean_full_jd: jd,
              attendance_terms: card.attendance_terms, hr_active: detail.hr_active,
              apply_method: "boss_chat", apply_target: card.url, extra_evidence: detail.button_text,
            });
            await checkpoint();
          } catch (error) {
            await checkAfterError(detailPage, error);
            result.status = "partial";
            result.error ||= "A BOSS job detail could not be read";
          }
        }
      }
      if (!listed.size && !(await readList(listPage)).empty) {
        result.status = "partial";
        result.error ||= "BOSS listing showed no readable job cards";
      }
    } catch (error) {
      await checkAfterError(listPage, error);
      result.status = "partial";
      result.error ||= "A BOSS listing page could not be read";
    } finally {
      if (progressed && nextIndex !== undefined) {
        if (result.details_checked - detailsBefore >= maxJobs) queryTruncated = true;
        result.next_query_idx = nextIndex;
        queriesVisited++;
      }
      await checkpoint();
    }
  }

  if (config.quick === true || config.include_feed !== false) {
    await scan("https://www.zhipin.com/web/geek/recommend", "recommendations", "",
      Math.min(quickDetailCap(config, queries.length, config.max_feed_jobs ?? 25),
        Math.floor((config.max_details_budget ?? Infinity) * 0.4)),
      config.quick === true ? 1 : config.max_feed_pages ?? 8);
  }

  for (const { city, keyword, nextIndex } of queries) {
    if (result.stop_reason) return;
    const cityName = String(city).replace(/市$/, "");
    const code = config.city_codes?.[cityName] || cityCodes[cityName] ||
      (/^\d{9}$/.test(cityName) ? cityName : "");
    if (!/^\d{9}$/.test(code)) {
      result.status = "partial";
      result.error ||= "A BOSS city has no known city code: " + city;
      result.next_query_idx = nextIndex;
      await checkpoint();
    } else {
      const query = new URL("https://www.zhipin.com/web/geek/jobs");
      query.searchParams.set("city", code);
      query.searchParams.set("query", keyword);
      await scan(query.href, "search", city, quickDetailCap(config, queries.length, config.max_jobs_per_keyword ?? 25),
        config.quick === true ? 1 : config.max_pages_per_keyword ?? 4, nextIndex);
    }
    if (result.stop_reason) return;
  }
  result.coverage_complete = !config.quick && !queryTruncated && queriesVisited > 0 &&
    queriesVisited === cities.length * (config.keywords || []).length;
});
