"""Controls in the 3D viewport: click + and -, or drag an arrow, to change the building.

They are there while an object of the building is selected. Whole numbers are buttons, sizes
are arrows:

    + / -  teal         modules along X
    + / -  magenta      modules along Y
    + / -  yellow       floors
    arrow  yellow       the floor height (first slab)
    arrow  pale yellow  how far the columns stick out above the roof
    arrow  orange       the height of the rebar
    arrows in a notch   L, U and T shapes: the width and the depth of the notch

While something changes only the geometry is rebuilt (fast). A moment after the last click,
or when the mouse is released, the building is rebuilt in full (UVs, ID mask) and one undo step
is added.

Русский: Контролы во вьюпорте: щёлкайте + и − или тяните стрелку, чтобы изменить здание. Они
есть, пока выделен объект здания. Счётные значения это кнопки, размеры это стрелки: бирюзовые
+/− это модули по X, пурпурные по Y, жёлтые это этажи; жёлтая стрелка это высота этажа,
бледно-жёлтая выпуск колонн над крышей, оранжевая высота арматуры, стрелки в вырезе это ширина
и глубина выреза форм Г, П и Т. Пока что-то меняется, перестраивается только геометрия (быстро).
Чуть позже последнего щелчка или после отпускания мыши здание пересобирается полностью (UV,
ID-маска) и добавляется один шаг undo.
"""

import math
import time

import blf
import bpy
import gpu
from bpy.props import BoolProperty, IntProperty, StringProperty
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector

from . import builder

SETTLE = 0.3  # seconds of rest after a drag before the full rebuild / секунды покоя после перетаскивания до полной пересборки
CLICK_SETTLE = 0.7  # longer after a click, so a few clicks in a row make one full rebuild / после щелчка дольше: несколько щелчков подряд дают одну пересборку
BUTTON_RADIUS = 13.0  # pixels at UI scale 1 / пиксели при масштабе интерфейса 1
PAIR_GAP = 46.0  # between the centres of + and -, the number stands between them / между центрами + и −, между ними число
HEAVY = 0.15  # a preview slower than this (s) is not made on every mouse move / превью медленнее этого не делается на каждое движение мыши
OUT = 0.8  # metres: a handle stands this far outside the building / метры: на столько контрол вынесен за здание
BESIDE = 0.45  # metres: a column handle stands beside its column, not inside the rebar / метры: контрол колонны стоит рядом, а не внутри арматуры
MAX_MODULES = 60  # a drag stops here, so a slip of the mouse does not build a giant / на этом перетаскивание останавливается, чтобы не построить гиганта
MAX_FLOORS = 100

X, NX = Vector((1.0, 0.0, 0.0)), Vector((-1.0, 0.0, 0.0))
Y, Z = Vector((0.0, 1.0, 0.0)), Vector((0.0, 0.0, 1.0))

TEAL = (0.0, 0.85, 0.72)  # along X / вдоль X
MAGENTA = (1.0, 0.3, 0.85)  # along Y / вдоль Y
YELLOW = (1.0, 0.78, 0.1)  # up and down / вверх и вниз
PALE = (1.0, 0.92, 0.6)  # columns / колонны
ORANGE = (1.0, 0.5, 0.1)  # rebar / арматура
NOTCH_X = (0.55, 0.93, 0.87)  # paler: a notch of L, U, T / бледнее: вырез Г, П, Т
NOTCH_Y = (1.0, 0.68, 0.93)


def _iface(text):
    return bpy.app.translations.pgettext_iface(text)


def _name(p, key):
    """The translated name of a property, for the label next to a handle.

    Русский: Переведённое имя свойства для подписи у контрола.
    """
    return _iface(p.bl_rna.properties[key].name)


class Frame:
    """The numbers every handle needs, computed once per redraw from the properties.

    Русский: Числа, нужные всем контролам, считаются из свойств один раз за перерисовку.
    """

    def __init__(self, p):
        self.p = p
        self.size = p.module_size
        self.nx, self.ny = p.modules_x, p.modules_y
        self.ox, self.oy = builder.building_offset(p)
        self.width = self.nx * self.size
        self.depth = self.ny * self.size
        self.top = builder.total_height(p)
        self.bend = builder.bend_for(p, (self.ox, self.oy))
        self._layout = None

    @property
    def layout(self):
        if self._layout is None:
            self._layout = builder.column_layout(self.p)
        return self._layout

    def point(self, x, y, z):
        """A point given in the straight building (metres from its corner), in the world."""
        x, y = self.ox + x, self.oy + y
        if self.bend is not None:
            x, y = self.bend.point(x, y)
        return Vector((x, y, z))

    def turn(self, x, direction):
        """`direction` (X or Y of the straight building) as it points at `x` on the bent one."""
        if self.bend is None:
            return direction.copy()
        a = (self.ox + x - self.bend.xc) / self.bend.radius
        along = Vector((math.cos(a), -math.sin(a), 0.0))
        across = Vector((math.sin(a), math.cos(a), 0.0))
        return along * direction.x + across * direction.y + Z * direction.z

    def column(self, right, rebar):
        """(grid node, its layout) of the front column: the left one, or the right one; with `rebar`, one that has it."""
        nodes = [n for n, c in self.layout.items() if (c[1] if rebar else not c[4])]
        if not nodes:
            return None
        node = min(nodes, key=lambda n: (n[1], -n[0] if right else n[0]))
        return node, self.layout[node]

    def cut(self):
        """(width, depth) of the notch in modules as footprint_cells applies them, or None."""
        p = self.p
        most = {"L": self.nx - 1, "U": self.nx - 2, "T": (self.nx - 1) // 2}.get(p.shape)
        if most is None:
            return None
        cx, cy = min(p.shape_cut_x, most), min(p.shape_cut_y, self.ny - 1)
        return (cx, cy) if cx >= 1 and cy >= 1 else None


# A handle: where it is and which way it points, what value the drag changes, and the properties that value becomes.
# `frame(f)` returns (anchor, direction, value); `apply(f, value)` returns {property: new value}.
# Контрол: где стоит и куда смотрит, какое значение меняет перетаскивание и в какие свойства оно превращается.

class Handle:
    def __init__(self, colour, frame, apply, text, shown=lambda f: True, cone=False):
        self.colour = colour
        self.frame = frame
        self.apply = apply
        self.text = text
        self.shown = shown
        self.cone = cone


def _count(value, step, low, high, now):
    """`value` metres as a whole number of `step`, limited; a value typed above the limit is not cut down."""
    return int(min(max(round(value / step), low), max(high, now)))


# ----- modules and floors / модули и этажи ------------------------------------------------------------------------

def _modules_x(f):
    y = f.depth - f.size / 2  # the back row is there in every shape / задний ряд есть у любой формы
    return f.point(f.width + OUT, y, f.top * 0.4)


def _modules_y(f):
    return f.point(f.width / 2, f.depth + OUT, f.top * 0.4)


def _floors(f):
    return f.point(f.width / 2, -OUT, f.top + OUT)  # over the front, between the two column arrows / над передней гранью, между стрелками колонн


def _stair_buttons(f):
    """By the first stair, half a storey below its top; None without a stair.

    Русский: У первой лестницы, на пол-этажа ниже её верха; None, если лестницы нет.
    """
    cells = placed(f.p, "stair")
    if not cells:
        return None
    i, j = cells[0]
    levels = _stair_floors(f.p)
    z = builder.slab_top(f.p, levels) - f.p.floor_height / 2 if levels else 1.0
    return f.point((i + 0.5) * f.size, j * f.size, z)


def _podium_buttons(f):
    """In the middle of the tall first storey; None without a podium.

    Русский: Посередине высокого первого этажа; None без стилобата.
    """
    if not f.p.podium:
        return None
    return f.point(f.width * 0.2, -OUT, builder.slab_top(f.p, 1) / 2)


def _stair_floors(p):
    return min(p.stairs_up_to, p.floors)  # a stair never goes above the roof / лестница не выше крыши


# ----- counts that are more than one property / счётчики из нескольких свойств ------------------------------------

def _text_cells(cells):
    return "; ".join(f"{i + 1},{j + 1}" for i, j in cells)


def _count_cells(p, kind):
    on = p.shafts if kind == "shaft" else p.stairs
    return len(placed(p, kind)) if on else 0


def _count_values(kind):
    """Add or remove one shaft or stair, leaving the others where they are.

    Русский: Добавляет или убирает одну шахту или лестницу, остальные остаются на месте.
    """
    switch, field = ("shafts", "shaft_cells") if kind == "shaft" else ("stairs", "stairs_cells")

    def values(p, count):
        if count <= 0:
            return {switch: False}
        cells = placed(p, kind) if getattr(p, switch) else []
        if not cells and count == 1:  # the first one goes where it goes by default / первая встаёт по умолчанию
            result = {switch: True, field: ""}
            if kind == "shaft":
                result["shaft_count"] = 1
            return result
        taken = builder.shaft_cells(p) | builder.stair_cells(p)
        free = builder.footprint_cells(p) - taken
        cells = cells[:count]
        while len(cells) < count and free:
            near = cells[-1] if cells else (p.modules_x // 2, p.modules_y // 2)
            cell = min(free, key=lambda c: (abs(c[0] - near[0]) + abs(c[1] - near[1]), c))
            free.discard(cell)
            cells.append(cell)
        result = {switch: True, field: _text_cells(cells)}
        if kind == "shaft" and not p.stairs_cells.strip() and builder.stair_cells(p):
            result["stairs_cells"] = _text_cells(placed(p, "stair"))  # the stairs stay put / лестницы на месте
        return result

    return values


def _missing(p):
    return min(p.unfinished_floors, p.floors - 1) if p.unfinished else 0


def _missing_values(p, value):
    return {"unfinished": False} if value <= 0 else {"unfinished": True, "unfinished_floors": value}


def _unfinished_limit(p):
    return max((p.modules_x if p.unfinished_side in ("PX", "NX") else p.modules_y) - 1, 1)


def _low_point(f, along, z):
    """A point of the unfinished side: `along` metres from its outer face towards the middle.

    Русский: Точка недостроенной стороны: `along` метров от наружной грани к середине.
    """
    side = f.p.unfinished_side
    if side == "PX":
        return f.point(f.width - along, -OUT, z)
    if side == "NX":
        return f.point(along, -OUT, z)
    if side == "PY":
        return f.point(-OUT, f.depth - along, z)
    return f.point(-OUT, along, z)


def _missing_buttons(f):
    return _low_point(f, 0.0, builder.slab_top(f.p, f.p.floors - _missing(f.p)) + 1.5)


def _width_buttons(f):
    if _missing(f.p) < 1:
        return None
    width = min(f.p.unfinished_modules, _unfinished_limit(f.p))
    return _low_point(f, width * f.size, builder.slab_top(f.p, f.p.floors - _missing(f.p)) + 1.5)


def _count_buttons(kind, shift):
    """Over the roof by the first shaft or stair; by the middle of the roof when there is none.

    Русский: Над крышей у первой шахты или лестницы; у середины крыши, если их нет.
    """
    def anchor(f):
        cells = placed(f.p, kind) if _count_cells(f.p, kind) else []
        if cells:
            i, j = cells[0]
            return f.point((i + 0.5 + shift) * f.size, (j + 0.5) * f.size, f.top + 3.5)
        return f.point(f.width / 2 + shift * 2 * f.size, f.depth / 2, f.top + 3.5)

    return anchor


# A pair of buttons: the name it is known by, where it stands, its colour, the lowest and highest value a click gives,
# the value shown, the caption under it and the properties the new value becomes (None: the property of that name).
# Пара кнопок: имя, где стоит, цвет, наименьшее и наибольшее значение, до которых доводит щелчок, показываемое
# значение, подпись под парой и свойства, в которые превращается новое значение (None: свойство с этим именем).
BUTTONS = (
    ("modules_x", _modules_x, TEAL, 1, lambda p: max(MAX_MODULES, p.modules_x), lambda p: p.modules_x, "X", None),
    ("modules_y", _modules_y, MAGENTA, 1, lambda p: max(MAX_MODULES, p.modules_y), lambda p: p.modules_y, "Y", None),
    ("floors", _floors, YELLOW, 1, lambda p: max(MAX_FLOORS, p.floors), lambda p: p.floors, "Floors", None),
    ("stairs_up_to", _stair_buttons, (0.45, 1.0, 0.35), 0, lambda p: p.floors, _stair_floors, "Stair floors", None),
    ("podium_levels", _podium_buttons, (0.68, 0.52, 1.0), 2, lambda p: 6, lambda p: p.podium_levels, "Podium", None),
    ("stair_count", _count_buttons("stair", 0.0), (0.45, 1.0, 0.35), 0, lambda p: MOVERS,
     lambda p: _count_cells(p, "stair"), "Stairs", _count_values("stair")),
    ("lift_count", _count_buttons("shaft", 0.0), (1.0, 0.45, 0.35), 0, lambda p: MOVERS,
     lambda p: _count_cells(p, "shaft"), "Lifts", _count_values("shaft")),
    ("unfinished_floors", _missing_buttons, (0.45, 0.75, 1.0), 0, lambda p: p.floors - 1, _missing,
     "Missing floors", _missing_values),
    ("unfinished_modules", _width_buttons, (0.45, 0.75, 1.0), 1, _unfinished_limit,
     lambda p: min(p.unfinished_modules, _unfinished_limit(p)), "Unfinished width", None),
)


def _floor_height(f):
    z = builder.slab_top(f.p, 1)
    return f.point(-OUT, 0.0, z), Z, z


def _set_floor_height(f, v):
    levels = f.p.podium_levels if f.p.podium else 1
    height = round(v / levels, 1)
    return {"floor_height": min(max(height, 2.0), max(8.0, f.p.floor_height))}


# ----- columns and rebar / колонны и арматура --------------------------------------------------------------------

def _column(f):
    (i, j), (top, _rebar, _shift, _roof, _trimmed) = f.column(False, False)
    return f.point(i * f.size - BESIDE, j * f.size - BESIDE, top), Z, top


def _set_column(f, v):
    _node, (top, _rebar, _shift, roof, _trimmed) = f.column(False, False)
    random_part = top - roof - f.p.column_extension  # this column's own random addition / случайная добавка этой колонны
    return {"column_extension": round(max(v - roof - random_part, 0.0), 2)}


def _rebar(f):
    (i, j), (top, _has, shift, _roof, _trimmed) = f.column(True, True)
    z = top + f.p.rebar_height + shift
    return f.point(i * f.size + BESIDE, j * f.size - BESIDE, z), Z, z


def _set_rebar(f, v):
    _node, (top, _has, shift, _roof, _trimmed) = f.column(True, True)
    return {"rebar_height": round(max(v - top - shift, 0.1), 2)}


def _railing(f):
    z = builder.slab_top(f.p, 1) + f.p.railing_height
    return f.point(f.width * 0.75, -OUT * 0.5, z), Z, z


def _set_railing(f, v):
    return {"railing_height": round(min(max(v - builder.slab_top(f.p, 1), 0.4), 3.0), 2)}


# ----- the notches of L, U and T / вырезы Г, П и Т ----------------------------------------------------------------

def _notch_z(f):
    return f.top * 0.35


def _is(shape):
    return lambda f: f.p.shape == shape and f.cut() is not None


def _l_width(f):
    cx, cy = f.cut()
    x = (f.nx - cx) * f.size
    return f.point(x, cy * f.size / 2, _notch_z(f)), NX, cx * f.size


def _l_depth(f):
    cx, cy = f.cut()
    return f.point(f.width - cx * f.size / 2, cy * f.size, _notch_z(f)), Y, cy * f.size


def _u_left(f):
    return (f.nx - f.cut()[0]) // 2


def _u_width(f):
    cx, cy = f.cut()
    x = (_u_left(f) + cx) * f.size
    return f.point(x, cy * f.size / 2, _notch_z(f)), X, cx * f.size / 2


def _u_depth(f):
    cx, cy = f.cut()
    return f.point((_u_left(f) + cx / 2) * f.size, cy * f.size, _notch_z(f)), Y, cy * f.size


def _t_width_right(f):
    cx, cy = f.cut()
    return f.point(f.width - cx * f.size, cy * f.size / 2, _notch_z(f)), NX, cx * f.size


def _t_width_left(f):
    cx, cy = f.cut()
    return f.point(cx * f.size, cy * f.size / 2, _notch_z(f)), X, cx * f.size


def _t_depth_right(f):
    cx, cy = f.cut()
    return f.point(f.width - cx * f.size / 2, cy * f.size, _notch_z(f)), Y, cy * f.size


def _t_depth_left(f):
    cx, cy = f.cut()
    return f.point(cx * f.size / 2, cy * f.size, _notch_z(f)), Y, cy * f.size


def _set_cut_width(scale=1.0):
    def apply(f, v):
        most = {"L": f.nx - 1, "U": f.nx - 2, "T": (f.nx - 1) // 2}[f.p.shape]
        return {"shape_cut_x": int(min(max(round(v * scale / f.size), 1), most))}
    return apply


def _set_cut_depth(f, v):
    return {"shape_cut_y": int(min(max(round(v / f.size), 1), f.ny - 1))}


def _metres(f, value):
    return f"{value:g} {_iface('m')}"


def _text_cut(key, prop, index):
    return lambda f: f"{_name(f.p, prop)}: {f.cut()[index]}  ({_metres(f, f.cut()[index] * f.size)})"


HANDLES = (
    Handle(YELLOW, _floor_height, _set_floor_height,
           lambda f: f"{_name(f.p, 'floor_height')}: {f.p.floor_height:.1f} {_iface('m')}"),
    Handle(PALE, _column, _set_column,
           lambda f: f"{_name(f.p, 'column_extension')}: {f.p.column_extension:.2f} {_iface('m')}",
           shown=lambda f: f.column(False, False) is not None),
    Handle(ORANGE, _rebar, _set_rebar,
           lambda f: f"{_name(f.p, 'rebar_height')}: {f.p.rebar_height:.2f} {_iface('m')}",
           shown=lambda f: f.p.rebar and f.column(True, True) is not None),
    Handle((0.75, 0.85, 1.0), _railing, _set_railing,
           lambda f: f"{_name(f.p, 'railing_height')}: {f.p.railing_height:.2f} {_iface('m')}",
           shown=lambda f: f.p.railings),
    Handle(NOTCH_X, _l_width, _set_cut_width(), _text_cut("x", "shape_cut_x", 0), shown=_is("L"), cone=True),
    Handle(NOTCH_Y, _l_depth, _set_cut_depth, _text_cut("y", "shape_cut_y", 1), shown=_is("L")),
    Handle(NOTCH_X, _u_width, _set_cut_width(2.0), _text_cut("x", "shape_cut_x", 0), shown=_is("U"), cone=True),
    Handle(NOTCH_Y, _u_depth, _set_cut_depth, _text_cut("y", "shape_cut_y", 1), shown=_is("U")),
    Handle(NOTCH_X, _t_width_right, _set_cut_width(), _text_cut("x", "shape_cut_x", 0), shown=_is("T"), cone=True),
    Handle(NOTCH_X, _t_width_left, _set_cut_width(), _text_cut("x", "shape_cut_x", 0), shown=_is("T"), cone=True),
    Handle(NOTCH_Y, _t_depth_right, _set_cut_depth, _text_cut("y", "shape_cut_y", 1), shown=_is("T")),
    Handle(NOTCH_Y, _t_depth_left, _set_cut_depth, _text_cut("y", "shape_cut_y", 1), shown=_is("T")),
)


# ----- rebuilding while dragging / перестройка во время перетаскивания --------------------------------------------

_job = {"pending": False, "dirty": False, "changed": 0.0, "built": 0.0, "cost": 0.0, "settle": SETTLE}
_buttons = []  # the live button groups / живые группы кнопок
_groups = []  # the live gizmo groups, to know whether a handle is being dragged / живые группы, чтобы знать, тащат ли контрол


def dragging():
    """True while one of the handles is being dragged.

    Русский: True, пока какой-то контрол тащат.
    """
    alive = []
    result = False
    for group in _groups:
        try:
            result = any(gz.is_modal for gz in group.arrows) or any(m[2].is_modal for m in group.movers) or result
            alive.append(group)
        except (ReferenceError, AttributeError):  # the viewport was closed / вьюпорт закрыли
            continue
    _groups[:] = alive
    return result


def _preview():
    context = bpy.context
    start = time.perf_counter()
    builder.rebuild(context, context.scene.construction_builder, preview=True)
    _job["built"] = time.perf_counter()
    _job["cost"] = _job["built"] - start
    _job["dirty"] = False


def _rested(cost):
    return cost < HEAVY or time.perf_counter() - _job["built"] >= cost


def change(values, settle=SETTLE):
    """Set the properties a handle asked for and rebuild; nothing happens if they are already so.

    Русский: Выставляет свойства, которые просит контрол, и перестраивает; если они уже такие,
    ничего не происходит.
    """
    props = bpy.context.scene.construction_builder
    changed = False
    for key, value in values.items():
        old = getattr(props, key)
        if (abs(old - value) > 1e-5) if isinstance(value, float) else old != value:
            setattr(props, key, value)
            changed = True
    if not changed:
        return
    _job.update(pending=True, dirty=True, changed=time.monotonic(), settle=settle)
    if _rested(_job["cost"]):
        _preview()
    if not bpy.app.timers.is_registered(_settle):
        bpy.app.timers.register(_settle, first_interval=0.1)


def _settle():
    """Once the changes have stopped: the full rebuild and one undo step.

    Русский: Когда перетаскивание кончилось: полная пересборка и один шаг undo.
    """
    if not _job["pending"]:
        return None
    if dragging():
        if _job["dirty"] and _rested(_job["cost"]):  # a heavy building catches up while the mouse rests / тяжёлое здание догоняет, пока мышь стоит
            _preview()
        return 0.1
    if time.monotonic() - _job["changed"] < _job["settle"]:
        return 0.1
    _job["pending"] = False
    context = bpy.context
    if context.mode == "OBJECT":
        builder.rebuild(context, context.scene.construction_builder)
        bpy.ops.ed.undo_push(message="Edit Building")
    return None


# ----- the + and - buttons / кнопки + и − -------------------------------------------------------------------------

class CB_OT_step(bpy.types.Operator):
    """One more or one fewer module or floor (the + and - buttons in the viewport).

    Русский: На один модуль или этаж больше или меньше (кнопки + и − во вьюпорте).
    """

    bl_idname = "construction_builder.step"
    bl_label = "Add or Remove One"
    bl_options = {"INTERNAL"}  # the undo step is pushed after the full rebuild / шаг undo добавляется после полной пересборки

    key: StringProperty(options={"SKIP_SAVE"})
    delta: IntProperty(default=1, options={"SKIP_SAVE"})

    @classmethod
    def description(cls, context, properties):
        caption = next((b[6] for b in BUTTONS if b[0] == properties.key), properties.key)
        sign = "+1" if properties.delta > 0 else "-1"
        return f"{_iface(caption)} {sign}"

    def execute(self, context):
        props = context.scene.construction_builder
        button = next((b for b in BUTTONS if b[0] == self.key), None)
        if button is None:
            return {"CANCELLED"}
        _key, _anchor, _colour, low, high, shown, _caption, values = button
        now = shown(props)
        value = min(max(now + self.delta, low), high(props))
        if value == now:
            return {"CANCELLED"}
        change(values(props, value) if values else {self.key: value}, settle=CLICK_SETTLE)
        return {"FINISHED"}


def _circle(cx, cy, r, segments=28):
    return [(cx + math.cos(a) * r, cy + math.sin(a) * r) for a in (i * 2.0 * math.pi / segments for i in range(segments + 1))]


class CB_GT_button(bpy.types.Gizmo):
    """A round button of a fixed size on screen with a plus or a minus; the plus also shows the number.

    Русский: Круглая кнопка постоянного размера на экране с плюсом или минусом; плюс показывает и число.
    """

    bl_idname = "CB_GT_button"

    def setup(self):
        self.px = self.py = 0.0
        self.radius = BUTTON_RADIUS
        self.plus = True
        self.number = ""
        self.number_pos = (0.0, 0.0)
        self.caption = ""
        self.caption_pos = (0.0, 0.0)

    def test_select(self, context, location):
        return 0 if math.dist(location, (self.px, self.py)) <= self.radius * 1.25 else -1

    def draw(self, context):
        hot = self.is_highlight
        r = self.radius * (1.12 if hot else 1.0)
        rgb = tuple(self.color)
        shader = gpu.shader.from_builtin("UNIFORM_COLOR")

        def fill(points, color, kind="TRI_FAN"):
            batch = batch_for_shader(shader, kind, {"pos": points})
            shader.bind()
            shader.uniform_float("color", color)
            batch.draw(shader)

        gpu.state.blend_set("ALPHA")
        fill([(self.px, self.py)] + _circle(self.px, self.py, r), rgb + (1.0 if hot else 0.75,))
        k = r * 0.5
        dark = (0.05, 0.05, 0.05, 1.0)
        width = max(r * 0.16, 1.5)
        for vertical in ((False, True) if self.plus else (False,)):
            w, h = (width, k) if vertical else (k, width)
            fill([(self.px - w, self.py - h), (self.px + w, self.py - h), (self.px + w, self.py + h), (self.px - w, self.py + h)], dark)
        if self.number:
            blf.size(0, self.radius * 1.15)
            tw, th = blf.dimensions(0, self.number)
            x, y = self.number_pos[0] - tw / 2, self.number_pos[1] - th / 2
            pad = self.radius * 0.3
            fill([(x - pad, y - pad), (x + tw + pad, y - pad), (x + tw + pad, y + th + pad), (x - pad, y + th + pad)], (0.08, 0.08, 0.08, 0.85))
            blf.color(0, 1.0, 1.0, 1.0, 1.0)
            blf.position(0, x, y, 0.0)
            blf.draw(0, self.number)
        if self.caption:  # what the pair changes, under the minus / что меняет пара, под минусом
            blf.size(0, self.radius * 0.85)
            tw, _th = blf.dimensions(0, self.caption)
            blf.color(0, 1.0, 1.0, 1.0, 1.0)
            blf.enable(0, blf.SHADOW)
            blf.shadow(0, 5, 0.0, 0.0, 0.0, 0.9)
            blf.position(0, self.caption_pos[0] - tw / 2, self.caption_pos[1], 0.0)
            blf.draw(0, self.caption)
            blf.disable(0, blf.SHADOW)
        gpu.state.blend_set("NONE")


class CB_GGT_buttons(bpy.types.GizmoGroup):
    bl_idname = "CB_GGT_buttons"
    bl_label = "ConstructionBuilder Buttons"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_options = {"PERSISTENT"}

    @classmethod
    def poll(cls, context):
        return context.window_manager.construction_builder_handles and context.mode == "OBJECT" and building_selected(context)

    def setup(self, context):
        self.pairs = []
        for key, _anchor, colour, *_rest in BUTTONS:
            pair = []
            for delta in (1, -1):
                gz = self.gizmos.new(CB_GT_button.bl_idname)
                gz.color = colour
                gz.use_tooltip = True
                op = gz.target_set_operator(CB_OT_step.bl_idname)
                op.key = key
                op.delta = delta
                gz.plus = delta > 0
                pair.append(gz)
            self.pairs.append(pair)
        _buttons[:] = [self]

    def draw_prepare(self, context):
        f = Frame(context.scene.construction_builder)
        scale = context.preferences.system.ui_scale
        radius, gap = BUTTON_RADIUS * scale, PAIR_GAP * scale
        taken = []  # centres of the pairs on screen / центры пар на экране
        for kind in KINDS:  # and the rings: a button over a ring would be clicked instead of dragging it / и кольца: кнопка поверх кольца нажалась бы вместо перетаскивания
            for cell in placed(f.p, kind):
                ring = view3d_utils.location_3d_to_region_2d(context.region, context.region_data, mover_point(f, kind, cell))
                if ring is not None:
                    taken.append((ring.x, ring.y))
        for (_key, anchor, _colour, low, high, shown, caption, _values), (plus, minus) in zip(BUTTONS, self.pairs):
            point = anchor(f)
            spot = None if point is None else view3d_utils.location_3d_to_region_2d(context.region, context.region_data, point)
            if spot is None:  # nothing to change, or behind the camera / нечего менять или позади камеры
                plus.hide = minus.hide = True
                continue
            x, y = spot
            step = radius * 5
            for n in range(25):  # the first free place, looking left and right in turn: two pairs never cover each other / первое свободное место, по очереди влево и вправо: две пары не накрывают друг друга
                side = x + step * ((n + 1) // 2) * (1 if n % 2 else -1)
                if not any(abs(side - ox) < step - 0.5 and abs(y - oy) < gap + radius * 3 for ox, oy in taken):
                    x = side
                    break
            taken.append((x, y))
            value = shown(f.p)
            for gz, dy in ((plus, gap / 2), (minus, -gap / 2)):
                gz.px, gz.py, gz.radius = x, y + dy, radius
                gz.hide = False
            plus.number, plus.number_pos = str(value), (x, y)
            minus.number = ""
            minus.caption, plus.caption = _iface(caption), ""
            minus.caption_pos = plus.caption_pos = (x, y - gap / 2 - radius * 2.1)
            if minus.hide:  # at the lowest value the plus carries the caption / на нижнем пределе подпись несёт плюс
                plus.caption = minus.caption
            plus.hide = value >= high(f.p)  # nothing to add: the number stays on the minus / добавлять некуда: число остаётся у минуса
            minus.hide = value <= low
            if plus.hide:
                minus.number, minus.number_pos = str(value), (x, y)


# ----- moving a shaft or a stair / перемещение шахты и лестницы ---------------------------------------------------

MOVERS = 8  # at most this many shafts and this many stairs get a ring to drag / не больше стольких шахт и лестниц получают кружок
CORAL = (1.0, 0.45, 0.35)  # elevator shaft / лифтовая шахта
GREEN = (0.45, 1.0, 0.35)  # fire stair / пожарная лестница
KINDS = {"shaft": ("shaft_cells", CORAL, "Elevator Shaft"), "stair": ("stairs_cells", GREEN, "Fire Stair")}


def placed(p, kind):
    """The modules of the shafts or stairs in a stable order: as typed, else sorted.

    Русский: Модули шахт или лестниц в устойчивом порядке: как набраны, иначе по возрастанию.
    """
    cells = builder.shaft_cells(p) if kind == "shaft" else builder.stair_cells(p)
    ordered = []
    for token in getattr(p, KINDS[kind][0]).replace("|", ";").split(";"):
        try:
            x, y = (int(t) for t in token.split(","))
        except ValueError:
            continue
        if (x - 1, y - 1) in cells and (x - 1, y - 1) not in ordered:
            ordered.append((x - 1, y - 1))
    return ordered + sorted(cells - set(ordered))


def mover_point(f, kind, cell):
    """Where the ring of a shaft or stair is: above its module.

    Русский: Где кружок шахты или лестницы: над её модулем.
    """
    z = builder.slab_top(f.p, builder.cell_floors(f.p)[cell])
    z += f.p.shaft_extension + 0.3 if kind == "shaft" else 0.3
    return f.point((cell[0] + 0.5) * f.size, (cell[1] + 0.5) * f.size, z)


def move_to(kind, index, cell):
    """Put shaft or stair number `index` into the module `cell`; a taken module swaps the two.

    Русский: Переносит шахту или лестницу номер `index` в модуль `cell`; занятый модуль меняет их
    местами.
    """
    props = bpy.context.scene.construction_builder
    cells = placed(props, kind)
    if index >= len(cells) or cell == cells[index]:
        return
    other = builder.stair_cells(props) if kind == "shaft" else builder.shaft_cells(props)
    if cell in other:  # a shaft and a stair cannot share a module / шахта и лестница не могут делить модуль
        return
    if cell in cells:
        cells[cells.index(cell)] = cells[index]
    cells[index] = cell
    values = {KINDS[kind][0]: "; ".join(f"{i + 1},{j + 1}" for i, j in cells)}
    if kind == "shaft" and not props.stairs_cells.strip() and builder.stair_cells(props):
        stairs = placed(props, "stair")  # keep the stairs where they are / лестницы остаются на месте
        values["stairs_cells"] = "; ".join(f"{i + 1},{j + 1}" for i, j in stairs)
    change(values)


_drag = {}  # the height of the plane a ring is dragged in / высота плоскости, в которой тащат кружок


def _mover_values(kind, index):
    def get():
        f = Frame(bpy.context.scene.construction_builder)
        cells = placed(f.p, kind)
        if index >= len(cells):
            return (0.0, 0.0, 0.0)
        point = mover_point(f, kind, cells[index])
        _drag[(kind, index)] = point.z
        return point

    def set_(value):
        context = bpy.context
        f = Frame(context.scene.construction_builder)
        point = Vector(value)
        rv3d, region = context.region_data, context.region
        if rv3d is not None and region is not None:  # the mouse moves in the screen plane: find the spot on the roof under it / мышь ходит в плоскости экрана: ищем точку на крыше под ней
            screen = view3d_utils.location_3d_to_region_2d(region, rv3d, point)
            if screen is None:
                return
            start = view3d_utils.region_2d_to_origin_3d(region, rv3d, screen)
            ray = view3d_utils.region_2d_to_vector_3d(region, rv3d, screen)
            if abs(ray.z) > 1e-4:
                point = start + ray * ((_drag.get((kind, index), point.z) - start.z) / ray.z)
        size = f.size
        cell = min(
            builder.footprint_cells(f.p),
            key=lambda c: (f.point((c[0] + 0.5) * size, (c[1] + 0.5) * size, point.z) - point).length,
        )
        move_to(kind, index, cell)

    return get, set_


# ----- the arrows / стрелки ---------------------------------------------------------------------------------------

def _values(index):
    """get and set of the arrow number `index`.

    Русский: get и set стрелки с номером `index`.
    """
    handle = HANDLES[index]

    def get():
        f = Frame(bpy.context.scene.construction_builder)
        return handle.frame(f)[2] if handle.shown(f) else 0.0

    def set_(value):
        f = Frame(bpy.context.scene.construction_builder)
        if handle.shown(f):
            change(handle.apply(f, value))

    return get, set_


def building_selected(context):
    """Is the active object a selected part of the building?

    Русский: Активный объект это выделенная часть здания?
    """
    obj = context.active_object
    collection = bpy.data.collections.get(builder.COLLECTION_NAME)
    return bool(obj and collection and obj.select_get() and collection.objects.get(obj.name) == obj)


class CB_GGT_building(bpy.types.GizmoGroup):
    bl_idname = "CB_GGT_building"
    bl_label = "ConstructionBuilder Handles"
    bl_space_type = "VIEW_3D"
    bl_region_type = "WINDOW"
    bl_options = {"3D", "PERSISTENT"}

    @classmethod
    def poll(cls, context):
        return context.window_manager.construction_builder_handles and context.mode == "OBJECT" and building_selected(context)

    def setup(self, context):
        self.arrows = []
        for index, handle in enumerate(HANDLES):
            gz = self.gizmos.new("GIZMO_GT_arrow_3d")
            get, set_ = _values(index)
            gz.target_set_handler("offset", get=get, set=set_)
            gz.color = gz.color_highlight = handle.colour
            gz.alpha = 0.8
            gz.alpha_highlight = 1.0
            gz.scale_basis = 1.2
            gz.line_width = 3.0
            gz.use_draw_modal = True
            gz.use_draw_value = False
            gz.draw_style = "NORMAL" if handle.cone else "BOX"  # a cone along X, a box along Y and Z / конус вдоль X, кубик вдоль Y и Z
            self.arrows.append(gz)
        self.movers = []
        for kind, (_prop, colour, _label) in KINDS.items():
            for index in range(MOVERS):
                gz = self.gizmos.new("GIZMO_GT_move_3d")
                get, set_ = _mover_values(kind, index)
                gz.target_set_handler("offset", get=get, set=set_)
                gz.color = gz.color_highlight = colour
                gz.alpha = 0.85
                gz.alpha_highlight = 1.0
                gz.scale_basis = 0.18
                gz.line_width = 5.0
                gz.draw_style = "RING_2D"
                gz.draw_options = {"ALIGN_VIEW"}
                gz.use_draw_modal = True
                self.movers.append((kind, index, gz))
        _groups.append(self)

    def draw_prepare(self, context):
        f = Frame(context.scene.construction_builder)
        cells = {kind: placed(f.p, kind) for kind in KINDS}
        for kind, index, gz in self.movers:
            gz.hide = index >= len(cells[kind])
            if not gz.hide and not gz.is_modal:
                gz.matrix_basis = Matrix.Identity(4)  # its position is the `offset` value / его место это значение `offset`
        for handle, gz in zip(HANDLES, self.arrows):
            shown = handle.shown(f)
            gz.hide = not shown
            if not shown or gz.is_modal:  # the start of the axis must not move under a drag / начало оси не должно ползти под перетаскиванием
                continue
            anchor, direction, value = handle.frame(f)
            turn = Z.rotation_difference(direction).to_matrix().to_4x4()
            gz.matrix_basis = Matrix.Translation(anchor - direction * value) @ turn


# ----- the text next to a handle / подпись у контрола -------------------------------------------------------------

_draw_handle = None


def _text(context, world, text):
    point = view3d_utils.location_3d_to_region_2d(context.region, context.region_data, world)
    if point is None:
        return
    blf.size(0, 15.0 * context.preferences.system.ui_scale)
    blf.color(0, 1.0, 1.0, 1.0, 1.0)
    blf.enable(0, blf.SHADOW)
    blf.shadow(0, 5, 0.0, 0.0, 0.0, 0.9)
    blf.position(0, point.x + 22, point.y - 5, 0)
    blf.draw(0, text)
    blf.disable(0, blf.SHADOW)


def _draw_label():
    """Name and value of the handle under the mouse or being dragged.

    Русский: Имя и значение контрола под мышью или того, который тащат.
    """
    context = bpy.context
    if not context.window_manager.construction_builder_handles or context.region_data is None:
        return
    for group in _groups:
        try:
            if group.gizmos is None:
                continue
            for kind, index, gz in group.movers:
                if gz.hide or not (gz.is_modal or gz.is_highlight):
                    continue
                f = Frame(context.scene.construction_builder)
                cells = placed(f.p, kind)
                if index >= len(cells):
                    continue
                i, j = cells[index]
                _text(context, mover_point(f, kind, cells[index]), f"{_iface(KINDS[kind][2])}: {i + 1},{j + 1}  ({_iface('drag to move')})")
                return
            for handle, gz in zip(HANDLES, group.arrows):
                if gz.hide or not (gz.is_modal or gz.is_highlight):
                    continue
                f = Frame(context.scene.construction_builder)
                _text(context, handle.frame(f)[0], handle.text(f))
                return
        except (ReferenceError, AttributeError):
            continue


CLASSES = (CB_OT_step, CB_GT_button, CB_GGT_building, CB_GGT_buttons)


def register():
    global _draw_handle
    bpy.types.WindowManager.construction_builder_handles = BoolProperty(
        name="Handles in the Viewport",
        default=True,
        description="Show controls on the selected building: + and - buttons for the modules and floors, arrows "
        "to drag for the floor, column and rebar heights and for the notches of the L, U and T shapes",
    )
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    _draw_handle = bpy.types.SpaceView3D.draw_handler_add(_draw_label, (), "WINDOW", "POST_PIXEL")


def unregister():
    global _draw_handle
    if bpy.app.timers.is_registered(_settle):
        bpy.app.timers.unregister(_settle)
    _job["pending"] = False
    if _draw_handle is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_draw_handle, "WINDOW")
        _draw_handle = None
    _groups.clear()
    _buttons.clear()
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
    del bpy.types.WindowManager.construction_builder_handles
