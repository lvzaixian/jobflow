"use strict";

function resumePreview(opportunityId, available, view = "material") {
  const root = document.createElement("section");
  root.className = "preview";
  root.setAttribute("aria-label", "简历预览");

  const bar = document.createElement("div");
  bar.className = "preview-toolbar";
  const heading = document.createElement("strong");
  heading.textContent = "简历预览";
  bar.append(heading);

  const viewport = document.createElement("div");
  viewport.className = "preview-viewport";
  viewport.tabIndex = 0;
  viewport.setAttribute("aria-label", "简历内容");
  root.append(bar, viewport);

  const url = kind => "/api/files/resume/" + encodeURIComponent(opportunityId) + "/" + kind
    + "?view=" + encodeURIComponent(view);
  if (available.pdf) {
    const link = document.createElement("a");
    link.href = url("pdf");
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = "打开 PDF";
    bar.append(link);
  }

  const levels = [100, 125, 150, 200, 250, 300, 400];
  let zoom = 0;
  let page;
  const controls = document.createElement("div");
  controls.className = "preview-controls";
  const button = (caption, label, action) => {
    const control = document.createElement("button");
    control.type = "button";
    control.textContent = caption;
    control.setAttribute("aria-label", label);
    control.addEventListener("click", action);
    controls.append(control);
    return control;
  };
  const minus = button("−", "缩小简历", () => resize(zoom - 1));
  const reset = button("100%", "还原简历缩放", () => resize(0));
  const plus = button("+", "放大简历", () => resize(zoom + 1));
  function resize(index) {
    const ratio = levels[index] / levels[zoom];
    const left = viewport.scrollLeft;
    const top = viewport.scrollTop;
    page.classList.remove("zoom-" + levels[zoom]);
    zoom = index;
    page.classList.add("zoom-" + levels[zoom]);
    reset.textContent = levels[zoom] + "%";
    minus.disabled = zoom === 0;
    plus.disabled = zoom === levels.length - 1;
    viewport.scrollTo(left * ratio, top * ratio);
  }
  function showPage(element) {
    page = element;
    viewport.replaceChildren(page);
    if (!controls.isConnected) bar.insertBefore(controls, heading.nextSibling);
    resize(0);
  }
  function message(value) {
    const status = document.createElement("p");
    status.className = "empty";
    status.setAttribute("role", "status");
    status.textContent = value;
    viewport.replaceChildren(status);
  }
  function showPDF() {
    if (!available.pdf) {
      controls.remove();
      message(available.demo
        ? "演示模式示例简历：正式使用时，这里会直接展示编译好的单页 A4 定制简历高清预览。"
        : "暂无可预览的简历。材料准备好后，可以刷新工作台。");
      return;
    }
    const frame = document.createElement("iframe");
    frame.title = "内嵌简历 PDF";
    frame.src = url("pdf") + "#toolbar=0&view=FitH";
    showPage(frame);
  }

  if (available.png) {
    message("正在读取简历…");
    const image = document.createElement("img");
    image.alt = "简历预览";
    image.onload = () => showPage(image);
    image.onerror = showPDF;
    image.src = url("png");
  } else {
    showPDF();
  }
  return root;
}
