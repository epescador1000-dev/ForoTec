// Chat: consulta los mensajes nuevos cada 2 segundos y envía sin recargar la página.
// Es una mejora: sin JavaScript el chat funciona, pero hay que recargar.
(function () {
  "use strict";
  var caja = document.getElementById("mensajes");
  var form = document.getElementById("form-chat");
  var estado = document.getElementById("estado-chat");
  if (!caja || !form) return;
  var base = "/chat/" + caja.dataset.cid;
  var ultimo = parseInt(caja.dataset.ultimo, 10) || 0;
  // seqMin es el seq más alto que se ha visto al enviar o al leer. Se manda en cada consulta y el
  // servidor conserva el mayor; así una respuesta lenta no hace retroceder la sesión (tema 6.4).
  var seqMin = ultimo;
  var ocupado = false;   // indica que hay una consulta en curso
  var enviando = false;  // indica que hay un envío en curso

  function subir(seq) {
    if (typeof seq === "number" && seq > seqMin) seqMin = seq;
  }

  function aviso(texto) {
    estado.textContent = texto || "";
    estado.hidden = !texto;
  }

  // Agrega un mensaje al final de la conversación.
  function agregar(m) {
    var div = document.createElement("div");
    div.className = "mensaje" + (m.propio ? " propio" : "");
    var meta = document.createElement("span");
    meta.className = "nota";
    meta.textContent = m.autor + " · " + m.creado;
    var p = document.createElement("p");
    p.className = "texto";
    p.textContent = m.texto; // se usa textContent porque el texto llega sin escapar
    div.appendChild(meta);
    div.appendChild(p);
    if (m.enlace_externo) {
      var a = document.createElement("p");
      a.className = "aviso-enlace";
      a.textContent = "Enlace externo: verifica antes de abrirlo";
      div.appendChild(a);
    }
    caja.appendChild(div);
    caja.scrollTop = caja.scrollHeight;
  }

  // Pide los mensajes posteriores al último que ya se muestra.
  function consultar() {
    if (ocupado || enviando) return;
    ocupado = true;
    fetch(base + "/mensajes?despues_de=" + ultimo + "&seq_min=" + seqMin,
          {credentials: "same-origin"})
      .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, j: j}; }); })
      .then(function (res) {
        if (!res.ok) { aviso(res.j.mensaje || "No se pudieron cargar los mensajes."); return; }
        aviso("");
        subir(res.j.seq_min);
        res.j.mensajes.forEach(function (m) {
          if (m.seq > ultimo) { agregar(m); ultimo = m.seq; }
          subir(m.seq);
        });
      })
      .catch(function () { aviso("Sin conexión; reintentando..."); })
      .finally(function () { ocupado = false; });
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var datos = new FormData(form);
    enviando = true;
    fetch(form.action, {method: "POST", body: datos, credentials: "same-origin",
                        headers: {"X-Requested-With": "fetch"}})
      .then(function (r) { return r.json().then(function (j) { return {ok: r.ok, j: j}; }); })
      .then(function (res) {
        if (!res.ok) { aviso(res.j.mensaje || "No se pudo enviar."); return; } // se conserva el id_solicitud para reintentar
        subir(res.j.seq);
        form.elements.texto.value = "";
        form.elements.id_solicitud.value = res.j.siguiente_id; // el siguiente mensaje lleva un id nuevo
        aviso("");
      })
      .catch(function () { aviso("Sin conexión; vuelve a intentar."); })
      .finally(function () { enviando = false; consultar(); });
  });

  setInterval(consultar, 2000);
  caja.scrollTop = caja.scrollHeight;
})();
