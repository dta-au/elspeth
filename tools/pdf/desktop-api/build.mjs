// From the repository root: node tools/pdf/desktop-api/build.mjs
// Node 24, frontend's marked 16.4.2 and Playwright 1.62; see frontend package-lock.
// Set CHROMIUM_PATH to use an existing Chromium headless shell.
import { readFile, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { marked } from "../../../src/elspeth/web/frontend/node_modules/marked/lib/marked.esm.js";
import { chromium } from "../../../src/elspeth/web/frontend/node_modules/playwright/index.mjs";

const root = new URL("../../../", import.meta.url);
const edition = "docs/reference/remote-desktop-api/0.8.20/remote-desktop-api";
const source = await readFile(new URL(edition + ".md", root), "utf8");
const style = await readFile(new URL("print.css", import.meta.url), "utf8");
let fonts = "";
for (const [family, file] of [["Inter", "inter"], ["JetBrains Mono", "jetbrains-mono"]]) {
  const bytes = await readFile(new URL("website/fonts/" + file + ".woff2", root));
  fonts += `@font-face{font-family:"${family}";font-weight:100 900;src:url(data:font/woff2;base64,${bytes.toString("base64")})}`;
}
const browser = await chromium.launch({executablePath: process.env.CHROMIUM_PATH});
try {
  const page = await browser.newPage();
  await page.setContent(`<!doctype html><html lang="en"><meta charset="utf-8"><title>ELSPETH 0.8.20 · Remote desktop API</title><style>${fonts}${style}</style><body><main>${marked.parse(source)}</main></body></html>`);
  const plain = await page.evaluate(async () => {
    const main = document.querySelector("main");
    await document.fonts.ready;
    const textCopy = main.cloneNode(true);
    for (const link of textCopy.querySelectorAll("a")) {
      const target = link.getAttribute("href");
      if (!target.startsWith("#")) link.append(" (" + target + ")");
    }
    const paragraphs = Array.from(textCopy.children, block => {
      if (block.tagName !== "TABLE") return block.textContent.trim();
      const [header, ...rows] = block.rows;
      const fieldTable = ["Location", "Response field"].includes(header.cells[0].textContent.trim());
      if (fieldTable) {
        return Array.from(block.rows, row => Array.from(row.cells, cell => cell.textContent.trim()).join("  |  ")).join("\n");
      }
      return rows.map(row => {
        const cells = Array.from(row.cells, cell => cell.textContent.trim());
        return [cells[0], ...cells.slice(1).map((value, i) => "  " + header.cells[i+1].textContent + ": " + value)].join("\n");
      }).join("\n\n");
    });

    // Keep repository-relative references legible in a standalone print edition.
    const refs = [];
    for (const link of main.querySelectorAll("a")) {
      const target = link.getAttribute("href");
      if (target.startsWith("#") || target.startsWith("https://")) continue;
      refs.push([link.textContent, target]);
      link.href = "#companion-files";
    }
    const blocks = Array.from(main.children);
    const appendixStart = blocks.findIndex(node => node.tagName === "H2" && node.textContent === "Call reference");
    if (appendixStart < 0) throw Error("Missing call reference");
    const appendix = blocks.splice(appendixStart);
    const groups = [];
    for (const block of blocks) {
      if (/^H[1-3]$/.test(block.tagName)) groups.push({name:block.textContent, items:[]});
      else groups.at(-1).items.push(block);
    }
    const [intro, diagnose, samples, telemetry, workflow, replay, index, ...categories] = groups;
    if (categories.length !== 10 || diagnose.items[1].rows.length !== 14) throw Error("Review pagination for the revised guide");
    const html = nodes => nodes.map(node => node.outerHTML).join("\n");
    const section = (group, level=2) => `<h${level}>${group.name}</h${level}>${html(group.items)}`;
    const pages = [];
    function sheet(label, body, id="", extra="") {
      pages.push({label, body, id, extra});
    }
    const nav = [
      ["pdf-workflow-example", "PDF workflow example"],
      ["diagnostics", "Troubleshooting and live progress"],
      ["requests", "Manual requests and deployment telemetry"],
      ["additional-http-calls", "Endpoint index by feature"],
      ["call-reference", "Call reference by subject"],
      ["shared-response-models", "Shared response models"]
    ];
    sheet("Integration reference", `<div class="coverhead"><div class="brand">ELSPETH</div><h1>Remote desktop API</h1><div class="release">Client integration reference &nbsp; / &nbsp; Version 0.8.20</div></div>
      <div class="intro">${html(intro.items)}</div><h2>Contents</h2><nav class="contents"></nav>
      <aside id="companion-files"><h3>Companion files</h3><p>Paths are relative to this guide’s Markdown source.</p>${refs.map(([label,target])=>`<div><span>${label}</span> <code>${target}</code></div>`).join("")}</aside>`, "overview","cover");
    const callAnchor = call => "call-" + call.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/-$/, "");
    const workflowTable = workflow.items.find(node => node.tagName === "TABLE");
    for (const code of workflowTable.querySelectorAll("tbody td:first-child code")) {
      const [method, shorthand] = code.textContent.split(" ");
      const path = shorthand.split("?")[0]
        .replace(/^S\b/, "/api/sessions/{session_id}")
        .replace(/^R\b/, "/api/runs/{run_id}");
      const link = document.createElement("a");
      link.href = "#" + callAnchor(method + " " + path);
      code.replaceWith(link);
      link.append(code);
    }
    for (const cell of workflowTable.querySelectorAll("tbody td:first-child")) {
      cell.replaceChildren(...cell.querySelectorAll("a"));
    }
    sheet("Workflow example", section(workflow), "pdf-workflow-example","workflow");
    sheet("Workflow example", section(replay), "run-the-example");
    const rows = Array.from(diagnose.items[1].tBodies[0].rows);
    const ranges = [[0,4,"Connection and operation status"],[4,8,"Composer evidence and live execution"],[8,13,"Run diagnostics and provenance"]];
    for (const [start,end,title] of ranges) {
      const entries = rows.slice(start,end).map(row => {
        const [action,request,detail]=row.cells;
        return `<section class="entry"><h3>${action.innerHTML}</h3><div class="request">${request.innerHTML}</div><p>${detail.innerHTML}</p></section>`;
      }).join("");
      sheet("Troubleshooting", `<h2>${title}</h2>${diagnose.items[0].outerHTML}${entries}`, start===0?"diagnostics":"");
    }
    const commandBlock = samples.items.find(node => node.tagName === "PRE").querySelector("code");
    commandBlock.textContent = commandBlock.textContent.split("\n").map(command =>
      command.length > 84 ? command.replace(' "$BASE/', ' \\\n  "$BASE/') : command
    ).join("\n");
    sheet("Request examples", section(samples) + section(telemetry) + "<h2>Support and reconnects</h2>" + html(diagnose.items.slice(2)), "requests");

    function category(group) {
      const table = group.items.find(n => n.tagName==="TABLE");
      const rows = Array.from(table.tBodies[0].rows, row => {
        const [call,action,args] = row.cells;
        const params = args.textContent==="—" ? "" : `<div class="params">Query · ${args.innerHTML}</div>`;
        return `<tr><td><a href="#${callAnchor(call.textContent)}">${call.innerHTML}</a></td><td>${action.innerHTML}${params}</td></tr>`;
      }).join("");
      return `<section class="category"><h3>${group.name}</h3>${html(group.items.filter(n=>n!==table))}<table><thead><tr><th scope="col">Method and path</th><th scope="col">Desktop action / query parameters</th></tr></thead><tbody>${rows}</tbody></table></section>`;
    }
    // Pair short subjects and give the longer administration tables full pages.
    for (const [i,ids] of [[0,[0,1]],[1,[2,3]],[2,[4,5]],[3,[6,9]],[4,[7]],[5,[8]]]) {
      const heading=i===0 ? `<h2>${index.name}</h2>${html(index.items)}` : "";
      sheet("Endpoint index", heading + ids.map(id=>category(categories[id])).join(""), i===0?"additional-http-calls":"category-"+i,"index");
    }
    // Measure complete entries using the final page width and loaded print fonts.
    // Keeping each contract together also keeps the PDF bookmarks on its first line.
    const probe = document.createElement("article");
    probe.className = "sheet contracts";
    probe.innerHTML = '<header>Call reference</header><div class="content"></div><footer>Remote desktop API</footer>';
    document.body.append(probe);
    const content = probe.querySelector(".content");
    function fits(markup) {
      content.innerHTML = markup;
      return content.getBoundingClientRect().bottom < probe.querySelector("footer").getBoundingClientRect().top - 10;
    }
    const referenceTitle = appendix.shift();
    let guide = referenceTitle.outerHTML;
    while (appendix[0]?.tagName === "P") guide += appendix.shift().outerHTML;
    sheet("Call reference", guide + '<nav class="subjects"></nav>', "call-reference", "directory");
    const subjects = [];
    const models = [];
    let markup = "", pageId = "", subject = "", isModel = false;
    function flush() {
      if (markup) sheet(subject, markup, pageId, "contracts");
      pageId = "";
      markup = "";
    }
    while (appendix.length) {
      const heading = appendix.shift();
      if (heading.tagName === "H2") {
        flush();
        isModel = true;
        subject = heading.textContent;
        let intro = heading.outerHTML;
        while (appendix[0]?.tagName === "P") intro += appendix.shift().outerHTML;
        sheet(subject, intro + '<nav class="models"></nav>', "shared-response-models", "directory");
        continue;
      }
      if (!isModel && heading.tagName === "H3") {
        flush();
        subject = heading.textContent;
        pageId = "subject-" + subjects.length;
        subjects.push([pageId, subject]);
        markup = heading.outerHTML;
        continue;
      }
      const title = heading.textContent;
      if (heading.tagName !== (isModel ? "H3" : "H4")) throw Error("Unexpected heading: " + title);
      heading.id = isModel ? title.toLowerCase() : callAnchor(title);
      if (isModel) models.push([heading.id, title]);
      const nodes = [];
      while (appendix.length && !/^H[234]$/.test(appendix[0].tagName)) nodes.push(appendix.shift());
      for (const node of nodes) {
        const label = node.querySelector(":scope > strong:first-child");
        if (label && ["Behaviour.", "Arguments.", "Return values."].includes(label.textContent)) {
          node.className = "contract-label";
          label.textContent = label.textContent.slice(0,-1);
        }
      }
      const entry = '<section class="contract">' + heading.outerHTML + html(nodes) + '</section>';
      if (!fits(markup + entry)) flush();
      if (!fits(markup + entry)) throw Error("Oversize entry: " + title);
      markup += entry;
    }
    flush();
    probe.remove();
    main.innerHTML=pages.map(({label,body,id,extra},i)=>`<article class="sheet ${extra}" id="${id || "page-"+(i+1)}">
      <header aria-hidden="true"><span>ELSPETH &nbsp;/&nbsp; 0.8.20</span><span>${label}</span></header><div class="content">${body}</div>
      <footer aria-hidden="true"><span>Remote desktop API</span><span>${String(i+1).padStart(2,"0")} &nbsp;/&nbsp; ${pages.length}</span></footer></article>`).join("");
    function populateDirectory(selector, entries) {
      const sheets = Array.from(main.querySelectorAll(".sheet"));
      main.querySelector(selector).innerHTML = entries.map(([id,title]) => {
        const target = document.getElementById(id);
        if (!target) throw Error("Missing destination: " + id);
        const folio = sheets.indexOf(target.closest(".sheet")) + 1;
        return `<a href="#${id}"><span>${title}</span><b>${folio}</b></a>`;
      }).join("");
    }
    populateDirectory(".contents", nav);
    populateDirectory(".subjects", subjects);
    populateDirectory(".models", models);
    for (const link of main.querySelectorAll(".contract a")) {
      const target = document.getElementById(link.hash.slice(1));
      if (target) link.append(" (p. " + (Array.from(main.children).indexOf(target.closest(".sheet")) + 1) + ")");
    }
    for (const link of main.querySelectorAll('a[href^="#"]')) {
      if (!document.getElementById(link.hash.slice(1))) throw Error("Unresolved link: " + link.hash);
    }
    return paragraphs.join("\n\n")+"\n";
  });
  await page.emulateMedia({media:"print"});
  await page.evaluate(() => document.fonts.ready);
  const overflow = await page.locator(".sheet").evaluateAll(sheets => sheets.flatMap((sheet,i)=>{
    const footer = sheet.querySelector("footer").getBoundingClientRect();
    const bottom=sheet.querySelector(".content").getBoundingClientRect().bottom;
    const clipped=Array.from(sheet.querySelectorAll("td, pre, .request")).some(e=>e.scrollWidth>e.clientWidth+1);
    return bottom>footer.top-5 || clipped ? [{page:i+1,bottom,footer:footer.top,clipped}] : [];
  }));
  if (overflow.length) throw Error("Print overflow: "+JSON.stringify(overflow));
  await page.pdf({path:fileURLToPath(new URL(edition+".pdf",root)),preferCSSPageSize:true,printBackground:true,tagged:true,outline:true});
  await writeFile(new URL(edition+".txt",root),plain);
  console.log("Chromium",browser.version(),"pages",await page.locator(".sheet").count());
} finally {
  await browser.close();
}
