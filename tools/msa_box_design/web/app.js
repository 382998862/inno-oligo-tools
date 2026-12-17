/* MSA 框选引物探针设计 · 平台接入层：把原单文件应用装进 iframe（src 带令牌） */
(function () {
  "use strict";

  const TID = "msa_box_design";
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
