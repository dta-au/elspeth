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
    const [intro, diagnose, samples, telemetry, workflow, index, ...categories] = groups;
    if (categories.length !== 10 || diagnose.items[1].rows.length !== 14) throw Error("Review pagination for the revised guide");
    const html = nodes => nodes.map(node => node.outerHTML).join("\n");
    const section = (group, level=2) => `<h${level}>${group.name}</h${level}>${html(group.items)}`;
    const pages = [];
    function sheet(label, body, id="", extra="") {
      pages.push({label, body, id, extra});
    }
    const nav = [
      ["diagnostics", "Troubleshooting and live progress"],
      ["requests", "Manual requests and deployment telemetry"],
      ["pdf-workflow-example", "PDF workflow example"],
      ["additional-http-calls", "Endpoint index by feature"],
      ["call-reference", "Call reference · behaviour, arguments and return values"]
    ];
    sheet("Integration reference", `<div class="coverhead"><div class="brand">ELSPETH</div><h1>Remote desktop API</h1><div class="release">Integration reference &nbsp; / &nbsp; 0.8.20</div></div>
      <div class="intro">${html(intro.items)}</div><h2>Contents</h2><nav></nav>
      <aside id="companion-files"><h3>Companion files</h3><p>Paths are relative to this guide’s Markdown source.</p>${refs.map(([label,target])=>`<div><span>${label}</span> <code>${target}</code></div>`).join("")}</aside>`, "overview","cover");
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
    sheet("Workflow example", section(workflow), "pdf-workflow-example","workflow");

    const callAnchor = call => "call-" + call.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/-$/, "");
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
    let markup = referenceTitle.outerHTML;
    while (appendix[0]?.tagName === "P") markup += appendix.shift().outerHTML;
    let subject = "";
    let pageId = "call-reference";
    function finishPage() {
      sheet("Call reference", markup, pageId, "contracts");
      pageId = "";
      markup = "";
    }
    while (appendix.length) {
      let subjectHeading = "";
      if (appendix[0].tagName === "H3") {
        const heading = appendix.shift();
        subject = heading.textContent;
        subjectHeading = heading.outerHTML;
      }
      const heading = appendix.shift();
      if (heading.tagName !== "H4") throw Error("Expected a method and path");
      heading.id = callAnchor(heading.textContent);
      let entry = heading.outerHTML;
      while (appendix[0]?.tagName === "P") entry += appendix.shift().outerHTML;
      entry = '<section class="contract">' + entry + '</section>';
      if (!fits(markup + subjectHeading + entry)) {
        finishPage();
        subjectHeading ||= "<h3>" + subject + "</h3>";
      }
      markup += subjectHeading + entry;
      if (!fits(markup)) throw Error("Call exceeds page height: " + heading.textContent);
    }
    finishPage();
    probe.remove();
    main.innerHTML=pages.map(({label,body,id,extra},i)=>`<article class="sheet ${extra}" id="${id || "page-"+(i+1)}">
      <header aria-hidden="true"><span>ELSPETH &nbsp;/&nbsp; 0.8.20</span><span>${label}</span></header><div class="content">${body}</div>
      <footer aria-hidden="true"><span>Remote desktop API</span><span>${String(i+1).padStart(2,"0")} &nbsp;/&nbsp; ${pages.length}</span></footer></article>`).join("");
    main.querySelector("nav").innerHTML = nav.map(([id,title])=>`<a href="#${id}"><span>${title}</span><b>${String(1+pages.findIndex(p=>p.id===id)).padStart(2,"0")}</b></a>`).join("");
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
