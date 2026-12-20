# 只裁剪不改名，堆栈可读
-dontobfuscate
# CXR-S（cxr-service-bridge）：native 层按名字回调 Java（onMsgReceive / onDeviceConnected / Caps 字段等），整包保留
-keep class com.rokid.cxr.** { *; }
-keep interface com.rokid.cxr.** { *; }
-keepclasseswithmembernames class * { native <methods>; }
-dontwarn com.rokid.cxr.**
