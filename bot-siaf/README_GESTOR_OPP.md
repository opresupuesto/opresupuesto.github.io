# Aplicativo de Escritorio Gestor OPP — Registro Automático SIAF (Windows)

Aplicativo de escritorio independiente para el equipo técnico de la **Oficina de Planeamiento y Presupuesto (OPP)** que automatiza el registro de **Notas de Modificación Presupuestaria (Tipo 003)** y la **Descarga de Reportes SIAF** en **SIAF Operaciones en Línea** (`https://apps4.mineco.gob.pe/siafadmapp/`), sin ventana negra CMD y conectado en tiempo real con **Gestor OPP Web** mediante un puente HTTP local (`127.0.0.1:8765`).

---

## 1. Inicio rápido sin consola CMD (doble clic)

1. Descomprima **`Gestor_OPP_SIAF.zip`** en una carpeta local de su equipo (por ejemplo `C:\Gestor_OPP\`).
2. Haga doble clic sobre **`Gestor_OPP_SIAF.vbs`** (lanzador silencioso de escritorio).
3. **Solo la primera vez en esa PC**, el instalador automático ejecutará `iniciar_gestor_opp.bat --setup-only` para:
   - Crear las carpetas locales `datos/` y `logs/`.
   - Detectar o instalar **Python 3.12** (`winget` o página oficial marcando `"Add python.exe to PATH"`).
   - Crear el entorno virtual `.venv`, instalar `requirements.txt` y descargar el navegador Chromium de Playwright.
4. En adelante, al hacer doble clic en **`Gestor_OPP_SIAF.vbs`**, la ventana gráfica de **Gestor OPP SIAF** se abrirá directamente **sin consola negra CMD** y activará automáticamente el puente local en **`http://127.0.0.1:8765`**.

---

## 2. Compilar ejecutable independiente `.exe` (Opcional)

Si desea distribuir un archivo ejecutable único **`Gestor_OPP_SIAF.exe`** en equipos Windows:

1. Haga doble clic en **`compilar_exe.bat`**.
2. El script instalará PyInstaller dentro de `.venv` y generará `dist\Gestor_OPP_SIAF.exe` con las banderas `--noconsole --onefile`.

---

## 3. Estructura de carpetas y archivos

```text
Gestor_OPP/
├── Gestor_OPP_SIAF.vbs          # Lanzador silencioso de escritorio (sin CMD)
├── gestor_opp_gui.py            # Interfaz gráfica (tkinter/ttk) + puente HTTP 127.0.0.1:8765
├── gestor_opp_siaf.py           # Motor calibrado de las 4 etapas SIAF y reportes
├── selectores_siaf.json         # Mapa editable de selectores de siafadmapp
├── iniciar_gestor_opp.bat       # Instalador inicial y modo calibración (--calibrar)
├── compilar_exe.bat             # Compilador opcional a .exe independiente (PyInstaller)
├── requirements.txt             # Dependencias Python (playwright y requests)
├── README_GESTOR_OPP.md         # Esta guía
├── datos/
│   ├── cola_notas/              # Respaldos lote_notas_siaf*.json
│   └── reportes_siaf/
│       ├── gastos/              # Reportes de Gastos SIAF
│       ├── ingresos/            # Reportes de Ingresos SIAF
│       ├── marco_presupuestal/  # Reportes de Marco Presupuestal
│       └── ejecucion_ccp/       # Reportes de Ejecución (CCP / Devengado)
└── logs/                        # Resultados JSON y capturas de diagnóstico
```

---

## 4. Flujo A — Envío directo de Notas Tipo 003 desde Gestor OPP Web

1. Abra **`Gestor_OPP_SIAF.vbs`** en su PC (verá la insignia **`Puente local activo · 127.0.0.1:8765`**).
2. En **Gestor OPP Web**, ingrese a **`Registro y Ejecución → Bandeja de Requerimientos → Registro Automático SIAF`**.
   - El indicador superior mostrará automáticamente **`Aplicativo local conectado`**.
3. Haga clic en **`Registro SIAF`** en una fila individual o seleccione varias filas y pulse **`Enviar lote a SIAF`**.
   - Las notas y el `sessionToken` en memoria llegarán al instante a la pestaña **`Registro de Notas SIAF`** de la ventana local (trayéndola al frente).
   - Como respaldo offline, el botón **`JSON`** descarga `lote_notas_siaf_<NRO_REQ>.json`, que puede cargarse con **`Cargar JSON...`**.
4. Marque opcionalmente **`Modo simulación (--dry-run)`** si desea validar grillas sin grabar, y pulse **`Iniciar Envío a SIAF`**.
5. Inicie sesión manualmente (usuario, clave y captcha) en Chromium y haga clic en **`Continuar`** en el diálogo gráfico.
6. La barra de progreso (`0% - 100%`) y el visor de eventos informarán en tiempo real cada fase:
   - **Etapa 1** (condicional): incorporación de clasificadores faltantes en Meta/Rubro.
   - **Etapa 2**: registro de Nota Tipo `003`, captura del N° Nota y verificación obligatoria.
   - **Etapa 3**: aprobación de Nota de Modificación Presupuestal.
   - **Etapa 4**: priorización y aprobación de PCA.
   - **Sincronización**: actualización automática del estado en **Gestor OPP**.

---

## 5. Flujo B — Descarga Automática de Reportes SIAF

1. En la ventana **Gestor OPP SIAF**, abra la pestaña **`Descarga de Reportes SIAF`**.
2. Marque los reportes requeridos (**Gastos**, **Ingresos**, **Marco Presupuestal**, **Ejecución CCP**), elija el ejercicio/mes y pulse **`Iniciar Descarga de Reportes`**.
3. Inicie sesión en SIAF Web y haga clic en **`Continuar`**: los archivos se guardarán ordenados en `datos/reportes_siaf/`.

---

## 6. Seguridad

- **Sin credenciales almacenadas:** jamás se guardan contraseñas del SIAF ni el `sessionToken` de Gestor OPP en archivos `.zip`, `.json` o `.log`; el puente local mantiene el token únicamente en memoria RAM.
- **Control presencial:** el inicio de sesión y captcha de SIAF Web siempre los realiza el Técnico OPP.
