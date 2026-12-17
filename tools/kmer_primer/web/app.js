/* k-mer 引物分析 · 平台接入层
   原应用是单文件 HTML（tools/kmer_primer/web/app.html），这里只做一件事：
   把它装进 iframe，src 带上令牌（<script>/iframe 带不了请求头，走 query 令牌）。 */
(function () {
  "use strict";

  const TID = "kmer_primer";
  const FILE = "app.html";

  window.InnoTool = {
    id: TID,
    mount(host, shell) {
      const f = host.querySelector("#appFrame");
      const nb = host.querySelector("#btnNewTab");
      const ver = (shell.tool && shell.tool.version) || "1";
      const url = shell.withToken(`/api/tools/${TID}/asset/${FILE}?v=${ver}`);
      if (f) f.src = url;
      if (nb) nb.href = url;
    },
    unmount() { /* iframe 随宿主一起被外壳清掉，无需额外清理 */ },
  };
})();
