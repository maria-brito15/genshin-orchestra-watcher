const raiz = document.documentElement;
const botaoModo = document.querySelector("#modo");
const temas = document.querySelectorAll("button[data-tema]");

function guardar(chave, valor) {
  try { localStorage.setItem(chave, valor); } catch { /* navegação privada: só não lembra */ }
}
function atualizar() {
  for (const b of temas) b.setAttribute("aria-pressed", b.dataset.tema === raiz.dataset.tema);
  botaoModo.textContent = raiz.dataset.modo === "escuro" ? "Modo claro" : "Modo escuro";
}
for (const b of temas) {
  b.addEventListener("click", () => {
    raiz.dataset.tema = b.dataset.tema;
    guardar("orquestra-tema", b.dataset.tema);
    atualizar();
  });
}
botaoModo.addEventListener("click", () => {
  raiz.dataset.modo = raiz.dataset.modo === "escuro" ? "claro" : "escuro";
  guardar("orquestra-modo", raiz.dataset.modo);
  atualizar();
});
atualizar();
