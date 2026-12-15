import tkinter as tk
from tkinter import ttk

from .appearance import INK, ACCENT, px


def show_help(parent, directory):
    if "guide" in parent.children:
        window = parent.children["guide"]
        window.deiconify()
        window.lift()
        window.focus_set()
        return
    window = tk.Toplevel(parent, name="guide")
    window.title("WasteWatcher · как пользоваться")
    window.transient(parent)
    width = min(px(parent, 660), parent.winfo_screenwidth() - 48)
    height = min(px(parent, 600), parent.winfo_screenheight() - 90)
    window.geometry(f"{width}x{height}")
    frame = ttk.Frame(window, padding=12)
    frame.pack(fill="both", expand=True)
    ttk.Button(frame, text="Закрыть", command=window.destroy).pack(side="bottom", anchor="e", pady=(8,0))
    body = tk.Text(frame, wrap="word", bg="white", fg=INK, font=("Segoe UI", 11),
                   padx=14, pady=8, relief="flat", width=1, height=1)
    bar = ttk.Scrollbar(frame, command=body.yview)
    bar.pack(side="right", fill="y")
    body.configure(yscrollcommand=bar.set)
    body.pack(fill="both", expand=True)
    body.tag_configure("heading", font=("Segoe UI", 13, "bold"), foreground=ACCENT, spacing1=10, spacing3=3)
    sections = (
        ("С чего начать",
         "Выберите диск C: или отдельную папку и нажмите «Сделать снимок». Снимок сохраняет пути и размеры. "
         "Первый снимок покажет, чем занято место. Чтобы увидеть, что выросло, нужен второй."),
        ("Куда пропало место с утра?",
         "Откройте «История» и выберите «С запуска Windows» или «Свой период». Под графиком указаны время доступных "
         "замеров и самое большое снижение между соседними точками. Пробел на линии означает перерыв наблюдения. "
         "При быстром запуске Windows началом периода может оказаться предыдущая полная загрузка системы. "
         "Если за последний час завершилось меньше двух обходов, выберите «Два последних снимка». "
         "График и сравнение папок будут ограничены временем этих снимков."),
        ("Как найти папку и файл",
         "В таблице истории выберите выросшую папку и нажмите «Показать на карте». В режиме «Прирост» "
         "щёлкайте по плиткам, затем нажмите «Изменения файлов в этой ветви». Для папок сравниваются два снимка в периоде. "
         "Имена отдельных файлов сохраняются выборочно. Файл, появившийся и исчезнувший между обходами, может не попасть в историю."),
        ("Как собирать историю при закрытом окне",
         "Нажмите «Наблюдать в фоне». Для следующих входов поставьте галочку «Запускать фон при входе в Windows». "
         "Фон замеряет место примерно раз в минуту и периодически обходит папки. На слабом ПК для меньшей нагрузки "
         "можно выбрать только свою AppData. График по-прежнему относится ко всему диску. Для полного отключения "
         "нажмите «Остановить фон» и снимите галочку."),
        ("Что означают большие файлы и пропуски",
         "В «Крупных файлах» показаны до 200 файлов по занятому месту. В «На проверку» у каждого файла есть причина "
         "отбора. Размер и расположение сами по себе не означают, что файл можно удалить. В «Доступ и пропуски» "
         "видно, какие ветви не удалось измерить. Защищённые пути пропускаются, права доступа сохраняются."),
        ("Где лежат мои снимки",
         f"Текущая папка — {directory}\nСнимки и график находятся в history.sqlite3, журналы лежат рядом. "
         "В строке «Снимки и журналы» нажмите «Открыть» для просмотра в Проводнике или «Сменить…» для выбора другой истории. "
         "Для переноса остановите фон, закройте окно и скопируйте папку .wastewatcher целиком."),
        ("Быстрые клавиши",
         "F1 — эта справка. F2 — полная строка выбранной таблицы. F5 — сделать или отменить снимок. "
         "F8 — запустить или остановить фон. Esc — закрыть справку."),
    )
    for title, text in sections:
        body.insert("end", title + "\n", "heading")
        body.insert("end", text + "\n")
    body.configure(state="disabled")
    body.focus_set()
    window.bind("<Escape>", lambda event: window.destroy())
