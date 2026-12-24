# تشغيل youtube.rosakosha.com على Ubuntu

يفترض هذا الإعداد أن Nginx والتطبيق على الجهاز نفسه وأن شهادة HTTPS تعمل. اللوحة تتحكم في حساباتك وكل من يدخل إليها يستطيع إدارة النقل. خصص لها مستخدمًا واحدًا.

## 1. حماية الدومين قبل تفعيله

أنشئ كلمة مرور قوية عند الطلب. الأمر يحافظ على المستخدمين الموجودين إن كان الملف موجودًا.

```bash
sudo apt-get install apache2-utils
sudo touch /etc/nginx/i2y.htpasswd
sudo chown root:www-data /etc/nginx/i2y.htpasswd
sudo chmod 640 /etc/nginx/i2y.htpasswd
sudo htpasswd -B /etc/nginx/i2y.htpasswd admin
```

داخل كتلة HTTPS التي تحمل `server_name youtube.rosakosha.com` استبدل كتلة `location /` الحالية بالتالية. احتفظ بإعدادات الشهادة. اجعل HTTP يحوّل إلى HTTPS فقط وتأكد من عدم وجود مسارات أخرى تتجاوز الحماية أو تعرض ملفات المشروع. استبدل 5000 إذا كنت تستخدم قيمة أخرى لـ `PORT`.

```nginx
location / {
    auth_basic "Private";
    auth_basic_user_file /etc/nginx/i2y.htpasswd;
    access_log off;
    client_max_body_size 2m;
    proxy_pass http://127.0.0.1:5000;
    proxy_set_header Host $host;
    proxy_set_header X-Remote-User $remote_user;
    proxy_set_header Authorization "";
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

يتحقق Nginx من كلمة المرور ويستبدل ترويسة المستخدم الواردة باسم المستخدم المسجل. يعتمد التطبيق على هذا الإعداد. أبقِ منفذ التطبيق محليًا ولا تسمح بالوصول المباشر إليه. تعطيل سجل الوصول هنا يمنع تسجيل رمز العودة من Google في ذلك السجل.

```bash
sudo nginx -t && sudo systemctl reload nginx
curl -I https://youtube.rosakosha.com/
```

توقع `401` دون كلمة المرور. تحقق من الحماية قبل المتابعة.

## 2. تفعيل الدومين في التطبيق

حدّث ملفات التطبيق واحتفظ بمجلد البيانات وإعداداته. إن كنت تستخدم systemd أضف السطر التالي تحت `[Service]` في خدمة التطبيق عبر `sudo systemctl edit NAME.service`، واستبدل NAME باسم خدمتك.

```ini
[Service]
Environment="I2Y_PUBLIC_HOST=youtube.rosakosha.com"
```

ثم نفّذ `sudo systemctl daemon-reload` و`sudo systemctl restart NAME.service`. إذا كنت تستخدم مدير عمليات آخر أضف المتغير نفسه وأعد تشغيل التطبيق. شغّل عملية واحدة فقط لأن التطبيق يدير طابورًا في الخلفية.

للاختبار اليدوي فقط، بعد إيقاف أي نسخة تعمل، شغّل من مجلد المشروع بحساب التطبيق.

```bash
I2Y_PUBLIC_HOST=youtube.rosakosha.com bash run.sh
```

من نافذة أخرى نفّذ `curl -I -u admin https://youtube.rosakosha.com/` وأدخل كلمة المرور. توقع `200`. إذا ظهر `403` فتحقق من متغير الخدمة وترويستي `Host` و`X-Remote-User`.

## 3. ربط يوتيوب

في Google Cloud استخدم عميل OAuth من نوع **Web application** وأضف `https://youtube.rosakosha.com/` إلى **Authorized redirect URIs** بالشرطة الأخيرة. ارفع ملف JSON الخاص بهذا العميل من اللوحة ثم ابدأ الربط. لا تضع ملفات الأسرار داخل أي مجلد يقدمه Nginx مباشرة.
