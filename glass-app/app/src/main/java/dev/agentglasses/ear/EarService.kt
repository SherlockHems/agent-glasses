package dev.agentglasses.ear

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject

/**
 * 0.3.1 前台服务（类型 microphone）：托着 Core（录音、心跳、链路）。
 *
 * - Activity onCreate 时启动（界面在前台时起前台服务，麦克风权限在后台照样可用）
 * - START_STICKY：进程被系统杀掉后系统会重建服务（intent = null），这时引擎在服务里重建，并先发 life 事件 sticky_restart
 * - onTaskRemoved（任务被划掉）/ onDestroy 都先发 life 事件再做别的
 * - 通知用最低重要度、静音，免得在镜片上弹东西
 */
class EarService : Service() {

    companion object {
        const val CH_ID = "glassear_fgs"
        const val NOTIF_ID = 31

        fun start(ctx: Context, why: String) {
            val i = Intent(ctx, EarService::class.java).putExtra("why", why)
            try {
                if (Build.VERSION.SDK_INT >= 26) ctx.startForegroundService(i) else ctx.startService(i)
            } catch (t: Throwable) {
                Log.e(TAG, "启动前台服务失败", t)
                Core.peek()?.let { c ->
                    c.fgsState = "启动失败 ${t.javaClass.simpleName}: ${t.message}"
                    c.lifeNow("fgs_start_fail ${t.javaClass.simpleName}: ${t.message}", null)
                }
            }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        // 先尽快进前台（startForegroundService 后 5 秒内必须调 startForeground），再建 / 拿引擎
        goForeground()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val sticky = intent == null
        val existed = Core.peek() != null
        val core = Core.get(this, if (sticky) "service_sticky" else "service")
        core.svcStarts++
        if (sticky) {
            core.svcSticky++
            // 先发 life 事件再做别的
            core.lifeNow("sticky_restart（系统杀进程后重建服务，引擎${if (existed) "还在" else "重建"}）",
                JSONObject().put("flags", flags).put("start_id", startId))
        } else {
            core.lifeNow("svc_start why=${intent?.getStringExtra("why") ?: ""} n=${core.svcStarts}",
                JSONObject().put("flags", flags).put("start_id", startId))
        }
        if (core.fgsState != "ok") goForeground()
        core.syncWake("svc_start")
        if (sticky && core.ui == null) core.sendHello("sticky_restart")
        return START_STICKY
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        Core.peek()?.let { c ->
            c.taskRemovedCount++
            c.lifeNow("onTaskRemoved（任务被移除，前台服务继续跑）", null)
        }
        super.onTaskRemoved(rootIntent)
    }

    override fun onDestroy() {
        val c = Core.peek()
        c?.lifeNow("svc_onDestroy", null)
        c?.let { it.fgsState = "已停"; it.fgsSince = 0 }
        super.onDestroy()
    }

    private fun goForeground() {
        val c = Core.peek()
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CH_ID) == null) {
                val ch = NotificationChannel(CH_ID, "GlassEar 收音", NotificationManager.IMPORTANCE_MIN)
                ch.setSound(null, null)
                ch.enableVibration(false)
                ch.setShowBadge(false)
                nm.createNotificationChannel(ch)
            }
            val pi = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
            val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, CH_ID) else @Suppress("DEPRECATION") Notification.Builder(this)
            val n = b.setSmallIcon(android.R.drawable.ic_btn_speak_now)
                .setContentTitle("GlassEar ${BuildConfig.VERSION_NAME}")
                .setContentText("收音 / 心跳在跑")
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setContentIntent(pi)
                .build()
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(NOTIF_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            } else {
                startForeground(NOTIF_ID, n)
            }
            Core.peek()?.let { it.fgsState = "ok"; it.fgsSince = SystemClock.elapsedRealtime() }
            Log.i(TAG, "前台服务已启动（microphone）")
        } catch (t: Throwable) {
            Log.e(TAG, "startForeground 失败", t)
            val msg = "startForeground 失败 ${t.javaClass.simpleName}: ${t.message}"
            (Core.peek() ?: c)?.let { it.fgsState = msg; it.lifeNow(msg, null) }
        }
    }
}
