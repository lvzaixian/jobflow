async function readCards(page) {
  return evaluatePage(page, () => {
    const byId = new Map();
    for (const link of document.querySelectorAll(
      'a[href*="/explore/"],a[href*="/discovery/item/"],a[href*="/search_result/"]'
    )) {
      if (!link.getClientRects().length) continue;
      let url;
      try {
        url = new URL(link.href);
      } catch {
        continue;
      }
      const id = url.pathname.match(/^\/(?:explore|discovery\/item|search_result)\/([a-zA-Z0-9_-]{12,})\/?$/)?.[1];
      if (!id || !/(^|\.)xiaohongshu\.com$/.test(url.hostname)) continue;
      const token = url.searchParams.get("xsec_token") || "";
      const source = url.searchParams.get("xsec_source") || "pc_search";
      const card = link.closest("section,.note-item") || link;
      const preview = (card.innerText || "").trim();
      const title = card.querySelector(".title,.note-title")?.innerText?.trim() || preview.split("\n")[0];
      const company = card.querySelector(".company-name")?.innerText?.trim() || "";
      const existing = byId.get(id);
      if (!existing || (token && !existing.hasToken)) {
        const target = new URL("https://www.xiaohongshu.com/explore/" + id);
        if (token) {
          target.searchParams.set("xsec_token", token);
          target.searchParams.set("xsec_source", source);
        }
        byId.set(id, { id, url: target.href, hasToken: Boolean(token), title, company, preview: preview.slice(0, 300) });
      }
    }
    return [...byId.values()];
  });
}

async function readNote(page) {
  return evaluatePage(page, () => {
    const root = document.querySelector("#noteContainer,.note-detail-mask,.note-detail") || document;
    const text = (scope, selector) => scope.querySelector(selector)?.innerText?.trim() || "";
    const authorLink = root.querySelector('.author-container a[href*="/user/profile/"],.author-wrapper a[href*="/user/profile/"]');
    const authorId = authorLink?.pathname.split("/").filter(Boolean).pop();
    const comments = [...root.querySelectorAll(".comment-item")];
    const body = text(root, "#detail-desc,.note-content .desc,.note-text");
    const seenImgs = new Set();
    const images = [];
    for (const image of root.querySelectorAll(
      ".media-container img,.carousel img,.swiper-slide img,.note-slider img,.slider-container img,.note-content img"
    )) {
      const src = image.currentSrc || image.src || "";
      if (!/^https?:/.test(src) || /avatar|sticker|emoji|badge|\bicon\b/i.test(src + " " + image.className + " " + image.alt)) continue;
      if (image.naturalWidth && image.naturalWidth < 180 && image.naturalHeight && image.naturalHeight < 180) continue;
      const stem = src.split("!")[0].split("?")[0];
      if (seenImgs.has(stem)) continue;
      seenImgs.add(stem);
      images.push(src);
      if (images.length >= 12) break;
    }
    return {
      title: text(root, "#detail-title,.note-content .title,.note-title"),
      body,
      author: text(root, ".author-container .username,.author-wrapper .username,.author .name") ||
        authorLink?.innerText.trim() || "",
      published_text: text(root, ".note-content .date,.bottom-container .date,.publish-date"),
      pinned_comment: comments.find((node) => node.querySelector(".top-tag,.pinned,.top-icon") ||
        [...node.querySelectorAll("span")].some((span) => span.innerText.trim() === "置顶"))
        ?.querySelector(".content,.note-text")?.innerText.trim() || "",
      author_replies: [...new Set(comments.filter((node) => {
        const profile = node.querySelector('a[href*="/user/profile/"]');
        return (authorId && profile?.pathname.split("/").filter(Boolean).pop() === authorId) ||
          Boolean(node.querySelector(".author-tag,.author-label,.tag-author"));
      }).map((node) => text(node, ".content,.note-text")).filter(Boolean))].slice(0, 5),
      image_urls: images,
    };
  });
}

async function savePoster(page, imageUrl, outputPath) {
  try {
    const response = await page.fetch(imageUrl, { saveAs: outputPath, timeout: 12000 });
    if (!response.ok) throw new Error("Poster download failed");
    const bytes = await fs.readFile(outputPath);
    if (bytes.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) return sha256Hex(bytes);

    const png = await evaluatePage(page, async (encoded) => {
      const image = new Image();
      image.src = "data:application/octet-stream;base64," + encoded;
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = image.naturalWidth;
      canvas.height = image.naturalHeight;
      canvas.getContext("2d").drawImage(image, 0, 0);
      return canvas.toDataURL("image/png").split(",")[1];
    }, bytes.toString("base64"));
    if (!png) throw new Error("Poster could not be converted to PNG");
    const pngBytes = Buffer.from(png, "base64");
    await fs.writeFile(outputPath, pngBytes);
    return sha256Hex(pngBytes);
  } catch (error) {
    await checkAfterError(page, error);
    const clip = await evaluatePage(page, (url) => {
      const image = [...document.images].find((el) =>
        (el.currentSrc || el.src) === url && el.getClientRects().length);
      if (!image) return null;
      image.scrollIntoView({ block: "center", inline: "center" });
      const rect = image.getBoundingClientRect();
      const x = Math.max(0, rect.left);
      const y = Math.max(0, rect.top);
      const width = Math.min(innerWidth, rect.right) - x;
      const height = Math.min(innerHeight, rect.bottom) - y;
      return width > 1 && height > 1 ? { x, y, width, height } : null;
    }, imageUrl);
    try {
      if (!clip) throw new Error("Could not isolate poster image");
      await page.screenshot({ path: outputPath, clip });
      return sha256Hex(await fs.readFile(outputPath));
    } catch (captureError) {
      await fs.rm(outputPath, { force: true });
      throw captureError;
    }
  }
}

const recruitment = /实习|直招|内推|继任|招聘|岗位|职位|校招|招聘JD|简历|急招|招人|招募|寻人|intern|hiring/i;

function hasRichJD(body) {
  const jd = /职责|任职|要求|工作内容|岗位描述|负责|responsibilit|requirements/i.test(body);
  const apply = /[\w.+-]+@[\w.-]+\.[a-z]{2,}|https?:\/\/[^\s/]*(?:jobs\.|careers\.|mokahr|workday|zhipin\.com|shixiseng\.com)|https?:\/\/[^\s]+\/(?:jobs?|careers?|apply)(?:[/?#\s]|$)|(?:投递|网申|申请)(?:方式|链接|入口)\s*[：:]?\s*\S|(?:私信|发送|投递|请将|请把|请发).{0,16}简历|简历.{0,16}(?:私信|发送至|发到|投递至|邮箱)/i.test(body);
  return body.replace(/\s/g, "").length >= 180 && jd && apply;
}

async function sortLatest(page) {
  const pattern = "^(最新|最新发布|发布时间)$";
  if (await clickListControl(page, pattern, "Sort notes by latest")) return true;
  if (await clickListControl(page, "^筛选$", "Open note search filters")) {
    await sleep(300, 550);
    return clickListControl(page, pattern, "Sort notes by latest");
  }
  return false;
}

const result = {
  status: "success", posts: [], poster_paths: [], pages_checked: 0, details_checked: 0,
  skipped_prefilter: 0, skipped_known_count: 0, skipped_posters: 0, stop_reason: "", error: "",
};

await finishRun("jobflow-xhs-collect", result, async (config, task) => {
  const filters = collectorFilters(config, config.known_note_ids || []);
  const isKnown = collectorKnownKeys(config);
  filters.noisePatterns = [
    /^(?:全国)?(?:\d+届)?(?:秋招|春招|校招|实习).{0,8}(?:汇总|合集|日历|进度表|招聘群|信息表)/,
    ...(filters.noisePatterns || []),
  ];
  const seen = new Set();
  const skipped = new Set();
  const byUrl = new Map();
  const byHash = new Map();
  const listPage = await getWorkPage(task);
  let notePage;
  const checkpoint = () => writeCheckpoint(config._checkpoint_path, result);
  const cities = (config.cities || []).map((city) => String(city).trim().replace(/市$/, "")).filter(Boolean);
  const queries = new Set();
  for (const value of config.keywords || []) {
    const keyword = String(value).trim();
    if (!keyword) continue;
    queries.add(keyword);
    for (const city of cities) {
      if (!cities.some((name) => keyword.includes(name))) queries.add(city + " " + keyword);
    }
  }

  async function capturePosters(post) {
    if (!post.poster_needed) {
      result.skipped_posters++;
      return;
    }
    if (!post.image_urls.length) return;
    const directory = absolute(config.poster_dir, "poster_dir");
    await fs.mkdir(directory, { recursive: true });
    for (const [index, imageUrl] of post.image_urls.entries()) {
      if (post.poster_paths.length === 4) break;
      const temp = path.join(directory, "." + randomUUID() + ".png");
      try {
        let poster = byUrl.get(imageUrl);
        if (!poster) {
          await checkPage(notePage);
          const hash = await savePoster(notePage, imageUrl, temp);
          poster = byHash.get(hash);
          if (!poster) {
            const filename = path.join(directory, post.note_id + "_" + (index + 1) + "_" + hash.slice(0, 12) + ".png");
            await fs.rename(temp, filename);
            poster = { hash, filename };
            byHash.set(hash, poster);
            result.poster_paths.push(filename);
          }
          byUrl.set(imageUrl, poster);
        }
        if (post.poster_hashes.includes(poster.hash)) continue;
        post.poster_paths.push(poster.filename);
        post.poster_hashes.push(poster.hash);
        await checkpoint();
      } catch (error) {
        await checkAfterError(notePage, error);
        result.status = "partial";
        result.error ||= "A poster could not be saved";
      } finally {
        await fs.rm(temp, { force: true });
      }
    }
  }

  const quickKeywords = (cities.length ? cities : [""]).flatMap((city) =>
    (config.keywords || []).map((value) => String(value).trim()).filter(Boolean)
      .map((keyword) => city && !keyword.includes(city) ? city + " " + keyword : keyword));
  const searches = rotatedQueries(config, (config.quick === true ? quickKeywords : [...queries]).map((keyword) => {
    const url = new URL("https://www.xiaohongshu.com/search_result");
    url.searchParams.set("keyword", keyword);
    url.searchParams.set("source", "web_search_result_notes");
    return { keyword, url: url.href };
  }), result);
  const queryCount = searches.length;
  if (config.quick === true || config.scan_feed !== false) searches.unshift({ keyword: "", url: "https://www.xiaohongshu.com/explore" });

  result.coverage_complete = false;
  let queriesVisited = 0;
  let queryTruncated = false;
  for (const { keyword, url, nextIndex } of searches) {
    const quickFeed = !keyword && config.quick === true;
    const cap = quickDetailCap(config, queryCount, keyword ? config.max_new_posts_per_keyword ?? 15 :
      config.max_feed_posts ?? config.max_new_posts_per_keyword ?? 15);
    const maxPosts = keyword ? cap : Math.min(cap, Math.floor((config.max_details_budget ?? Infinity) * 0.4));
    const rounds = config.quick === true ? 1 : keyword ? config.max_pages_per_keyword ?? 18 : config.max_feed_pages ?? 8;
    if (maxPosts <= 0 && !quickFeed) continue;
    const listed = new Set();
    let idle = 0;
    let latest = false;
    let progressed = false;
    const detailsBefore = result.details_checked;
    try {
      for (let round = 0; round < rounds && idle < 3 && (result.details_checked - detailsBefore < maxPosts || quickFeed && round === 0); round++) {
        if (!takeBudget(config, result, "pages")) return;
        if (round === 0) {
          await navigate(listPage, url);
          await sleep(500, 900);
          await checkPage(listPage);
          if (keyword) latest = await sortLatest(listPage);
        } else if (!keyword || !await clickListControl(listPage, "^(下一页|加载更多|next)$", "Open more note results", true)) {
          await scrollList(listPage, "main,.feeds-container,.search-result-container,#exploreFeeds");
        }
        await sleep(700, 1200);
        await checkPage(listPage);
        const cards = await readCards(listPage);
        progressed = true;
        if (nextIndex !== undefined && round + 1 === rounds && cards.length) queryTruncated = true;
        const newOnPage = cards.filter((card) => !listed.has(card.id) && !isKnown(card)).length;
        const allKnown = latest && Array.isArray(config.known_keys) && cards.length && newOnPage === 0;
        idle = cards.some(({ id }) => !listed.has(id)) ? 0 : idle + 1;
        for (const card of cards) {
          if (result.details_checked - detailsBefore >= maxPosts) {
            if (nextIndex !== undefined) queryTruncated = true;
            break;
          }
          if (listed.has(card.id)) continue;
          listed.add(card.id);
          const decision = isKnown(card) ? { skip: true, reason: "known_id" } : shouldSkipCard(card, filters);
          if (decision.skip || (!keyword && !recruitment.test(card.preview))) {
            result.skipped_prefilter++;
            if (decision.reason === "known_id") {
              skipped.add(card.id);
              result.skipped_known_count = skipped.size;
            }
            continue;
          }
          if (seen.has(card.id)) continue;
          if (!takeBudget(config, result, "details")) return;
          seen.add(card.id);
          notePage ||= await task.newPage();
          try {
            await sleep(1000, 1800);
            await navigate(notePage, card.url);
            await sleep(450, 850);
            await checkPage(notePage);
            const note = await readNote(notePage);
            if (!note.body && !note.title && !note.image_urls.length) throw new Error("Empty note");
            const post = {
              note_id: card.id, url: "https://www.xiaohongshu.com/explore/" + card.id,
              ...note, body: cleanMultilineText(note.body), keyword,
              poster_paths: [], poster_hashes: [], poster_needed: !hasRichJD(note.body),
            };
            result.posts.push(post);
            await checkpoint();
            await capturePosters(post);
          } catch (error) {
            await checkAfterError(notePage, error);
            result.status = "partial";
            result.error ||= "A Xiaohongshu note could not be read";
          }
        }
        if (allKnown) break;
      }

      if (!listed.size && !await evaluatePage(listPage, () =>
        /没有(?:搜索到|找到)|暂无(?:相关|搜索)|无搜索结果/.test(document.body.innerText))) {
        result.status = "partial";
        result.error ||= "Xiaohongshu listing showed no readable note cards";
      }
    } catch (error) {
      await checkAfterError(listPage, error);
      result.status = "partial";
      result.error ||= "A Xiaohongshu listing could not be read";

    } finally {
      if (progressed && nextIndex !== undefined) {
        if (result.details_checked - detailsBefore >= maxPosts) queryTruncated = true;
        result.next_query_idx = nextIndex;
        queriesVisited++;
      }
      await checkpoint();
    }
  }
  result.coverage_complete = !config.quick && !queryTruncated && queriesVisited > 0 &&
    queriesVisited === queryCount;
});
