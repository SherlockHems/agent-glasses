package dev.agentglasses.nova

import kotlin.math.floor
import kotlin.math.sqrt

const val TAU = (Math.PI * 2).toFloat()
const val RAD = (Math.PI / 180).toFloat()

/** 六档亮度，主信息只用 MAX，装饰不超过 LOW。 */
object A {
    const val MAX = 1f
    const val HI = .78f
    const val MID = .54f
    const val LOW = .34f
    const val DIM = .2f
    const val HAIR = .11f
}

fun clamp(v: Float, a: Float = 0f, b: Float = 1f) = if (v < a) a else if (v > b) b else v
fun lerp(a: Float, b: Float, p: Float) = a + (b - a) * p
/** v 在 [a, b] 里走到几成（0..1）。 */
fun inv(v: Float, a: Float, b: Float): Float { val d = b - a; return clamp((v - a) / (if (d == 0f) 1e-9f else d)) }
fun sin(x: Float) = Math.sin(x.toDouble()).toFloat()
fun cos(x: Float) = Math.cos(x.toDouble()).toFloat()
fun exp(x: Float) = Math.exp(x.toDouble()).toFloat()
fun pow(x: Float, y: Float) = Math.pow(x.toDouble(), y.toDouble()).toFloat()
fun hyp(x: Float, y: Float) = sqrt(x * x + y * y)
fun sign(x: Float) = if (x > 0) 1f else if (x < 0) -1f else 0f
/** 取小数部分，负数也落在 [0, 1)。 */
fun frac(x: Float) = x - floor(x)
fun flr(x: Float) = floor(x).toInt()
/** 四舍五入（.5 往上），同 js 的 Math.round。 */
fun rnd(x: Float) = floor(x + .5f).toInt()

enum class Ease {
    LIN, OUT, IN, IO, EXPO,
    /** 冲过头再回来：锁定、卡位用。 */
    BACK;

    fun of(x: Float): Float = when (this) {
        LIN -> x
        OUT -> { val u = 1 - x; 1 - u * u * u }
        IN -> x * x * x
        IO -> if (x < .5f) 4 * x * x * x else { val u = -2 * x + 2; 1 - u * u * u / 2 }
        EXPO -> if (x >= 1) 1f else 1 - pow(2f, -10 * x)
        BACK -> { val u = x - 1; 1 + 2.4f * u * u * u + 1.4f * u * u }
    }
}

fun easeOut(x: Float) = Ease.OUT.of(x)
fun easeIn(x: Float) = Ease.IN.of(x)
fun easeIo(x: Float) = Ease.IO.of(x)
fun easeExpo(x: Float) = Ease.EXPO.of(x)
fun easeBack(x: Float) = Ease.BACK.of(x)

/** 可重复的伪随机（0..1）：同一个输入永远同一个值，和网页版逐位对得上，所以这里用 double。 */
fun hash(i: Int, s: Float = 0f): Float {
    val x = Math.sin(i * 127.1 + s * 311.7) * 43758.5453
    return (x - Math.floor(x)).toFloat()
}

/** 平滑噪声（0..1）。 */
fun noise(x: Float, s: Float = 0f): Float {
    val i = flr(x); val f = x - i
    return lerp(hash(i, s), hash(i + 1, s), f * f * (3 - 2 * f))
}

/** 只画变了的字：值没变就回上一次的字符串，免得每帧拼字。写成页面的成员，不要在 draw 里新建。 */
class IntText(private val make: (Int) -> String) {
    private var last = Int.MIN_VALUE
    private var s = ""
    fun of(v: Int): String { if (v != last) { last = v; s = make(v) }; return s }
}
