// vista previa de la tarjeta en /tienda/nueva. es un extra, sin js el form funciona igual
// la portada va en un canvas con createImageBitmap; con createObjectURL habria que abrir la CSP a blob:
(function () {
  'use strict';
  var fotos = document.getElementById('mk-fotos');
  if (!fotos) return;
  var lienzo = document.getElementById('mk-previa-foto');
  var vacia = document.getElementById('mk-previa-vacia');
  var estado = document.getElementById('mk-fotos-estado');
  var MAX = 4; // igual que en el servidor

  // lo que se escribe en el campo pasa a la tarjeta
  function enlazar(idCampo, idPrevia, defecto, formato) {
    var campo = document.getElementById(idCampo), previa = document.getElementById(idPrevia);
    if (!campo || !previa) return;
    function poner() {
      var v = campo.value.trim();
      previa.textContent = v ? (formato ? formato(v) : v) : defecto;
    }
    campo.addEventListener('input', poner);
    poner();
  }

  // "1500" -> "$1,500.00"; si no es numero se deja igual
  function dinero(v) {
    var n = Number(v.replace(/[$,\s]/g, ''));
    if (!isFinite(n) || n < 0) return v;
    return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  enlazar('mk-campo-titulo', 'mk-previa-titulo', 'Título');
  enlazar('mk-campo-precio', 'mk-previa-precio', 'Precio', dinero);
  enlazar('mk-campo-zona', 'mk-previa-zona', 'Zona');

  function limpiar() {
    lienzo.getContext('2d').clearRect(0, 0, lienzo.width, lienzo.height);
    lienzo.classList.remove('lista');
    vacia.hidden = false;
  }

  // dibuja la primera foto
  function dibujar(archivo) {
    if (!window.createImageBitmap) { limpiar(); vacia.textContent = archivo.name; return; }
    createImageBitmap(archivo).then(function (img) {
      // cuadrado del centro, como en el listado (object-fit: cover)
      var lado = Math.min(img.width, img.height);
      var ctx = lienzo.getContext('2d');
      ctx.clearRect(0, 0, lienzo.width, lienzo.height);
      ctx.drawImage(img, (img.width - lado) / 2, (img.height - lado) / 2, lado, lado,
                    0, 0, lienzo.width, lienzo.height);
      if (img.close) img.close();
      lienzo.classList.add('lista');
      vacia.hidden = true;
    }, function () { limpiar(); vacia.textContent = 'No se pudo leer la foto'; });
  }

  // al elegir fotos: aviso si son mas de 4 y se dibuja la portada
  fotos.addEventListener('change', function () {
    var n = fotos.files.length;
    fotos.setCustomValidity(n > MAX ? 'Sube como máximo 4 fotos.' : '');
    estado.textContent = n === 0 ? '' : n > MAX ? 'Elegiste ' + n + ' fotos; el máximo es 4.'
                       : (n === 1 ? '1 foto elegida.' : n + ' fotos elegidas; la primera es la portada.');
    estado.classList.toggle('error', n > MAX);
    vacia.textContent = 'Portada';
    if (n) dibujar(fotos.files[0]); else limpiar();
  });
})();
