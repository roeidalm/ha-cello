# Cello Parking for Home Assistant

Monitor Israeli on-street parking, choose a vehicle and zone, review tariffs and get an expiry reminder. This unofficial integration talks to Cello over HTTPS. It needs an existing account, an authorized client registration value and SMS verification. No phone app or desktop bridge is needed for polling.

[Add to HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=roeidalm&repository=ha-cello&category=integration) · [Dashboard and phone notifications](examples/README.md) · [Privacy](SECURITY.md)

## חניה בכחול־לבן עם סלו

הרכיב מציג חניות פעילות בחשבון, כולל חניה שהתחילה מחוץ ל־Home Assistant. אפשר לבחור רכב, עיר ואזור, לעיין בתעריפים ולהפעיל אוטומציות. הרכיב עוסק בחניה ברחוב. חניונים, תשלומי כבישי אגרה ושינוי מסלול המנוי מחוץ לתחום הרכיב.

**מה נבדק** — כניסה ישירות מ־Home Assistant באמצעות SMS, קריאת החניה הפעילה, רשימת הרכבים, המיקומים והתעריפים נבדקו מול השירות. הפעלה, הארכה וסיום נבדקו מול תגובות מדומות בלבד. פעולות אלה עשויות לחייב בתשלום או להפסיק את כיסוי החניה. עד לאימות מול החשבון שלכם, שמרו דרך חלופית לניהול חניה. היכולת להאריך תלויה בתנאי המקום ובתשובת Cello. אין הארכה אוטומטית כברירת מחדל.

### התקנה

נדרש Home Assistant מגרסה 2026.2. נדרש גם ערך רישום לקוח המתאים ל־Cello. זהו פרמטר לרישום הלקוח מול השירות, הנדרש עוד לפני שליחת מסרון. השיגו אותו ממקור מורשה ושמרו אותו באופן פרטי. המאגר וקובץ ההתקנה הציבורי אינם כוללים את הערך. קוד ה־SMS מתקבל בנפרד.

1. פתחו את [הרכיב ב־HACS](https://my.home-assistant.io/redirect/hacs_repository/?owner=roeidalm&repository=ha-cello&category=integration). לחלופין הוסיפו את `https://github.com/roeidalm/ha-cello` תחת **Custom repositories** מסוג **Integration**, ואז התקינו את **Cello Parking**. בהתקנה ידנית העתיקו את `custom_components/cello` לתיקיית `custom_components` בשרת.
2. הפעילו מחדש את Home Assistant. אם יש לכם קובץ פרטי בשם `cello_registration.txt`, אפשר להניח אותו לצד `configuration.yaml` או להזין את התוכן שלו בשדה הרישום במסך ההתחברות.
3. בהגדרות ← מכשירים ושירותים ← הוספת אינטגרציה, חפשו **Cello**. הזינו את מספר הטלפון, המתינו ל־SMS והזינו את שש הספרות. אם מופיעים מספר חשבונות, בחרו בחשבון המתאים.
4. ודאו שמספר הרכב, העיר ושעת סיום החניה תואמים לנתוני Cello. בחרו את זמן התזכורת דרך הגדרות האינטגרציה. שעת התצוגה בלוח תלויה באזור הזמן שהוגדר בשרת, ומומלץ לבחור `Asia/Jerusalem`.
5. הוסיפו את [לוח החניה](examples/dashboard.yaml) לפי [מדריך הדוגמאות](examples/README.md). הלוח משתמש בכרטיסים המובנים. ההארכה האוטומטית כלולה ברכיב ומופעלת בנפרד דרך הלוח.

### שימוש יום־יומי

חניה פעילה נבדקת כל דקה. כפתור הרענון מעדכן גם את רשימת הרכבים, הערים והתעריפים. בעת טעינה הרכיב בוחר בחניה פעילה קיימת אם יש כזו. אפשר לשנות את עיר היעד ואת האזור בלי לשנות חניה קיימת. בחירת יעד נשמרת בזיכרון עד לטעינה מחדש. הארכה וסיום מתייחסים למקום שבו הרכב הנבחר חונה בפועל.

| ישות | שימוש |
| --- | --- |
| `binary_sensor.cello_parking_active` | האם לרכב הנבחר יש חניה פתוחה לפי השרת |
| `sensor.cello_parking_starts` · `sensor.cello_parking_ends` | זמני התחלה וסיום |
| `sensor.cello_minutes_remaining` | זמן שנותר לפי שעון השרת, בעיגול למעלה |
| `binary_sensor.cello_expiring_soon` | חלון התזכורת לרכב הנבחר |
| `sensor.cello_active_location` · `sensor.cello_active_vehicle` | מקום ורכב בחניה הפעילה |
| `sensor.cello_current_cost` · `sensor.cello_current_duration` | אומדן העלות עד עכשיו וזמן שחלף בחניה הפעילה בשניות |
| `sensor.cello_today_cost` · `sensor.cello_today_duration` | עלות וזמן חניה בשניות לרכב הנבחר היום, כולל החניה הפעילה |
| `sensor.cello_settled_today` | חיובים מדווחים על חניות שהסתיימו היום. המאפיינים `seconds` ו־`count` מציגים זמן ומספר חניות |
| `sensor.cello_parking_amount` | צפי של Cello למלוא החניה עד מועד הסיום המתוכנן |
| `switch.cello_auto_extend` · `sensor.cello_auto_status` | הפעלת הארכה אוטומטית, מצב ההחלטה ומועדי הפעולות |
| `button.cello_skip_extension` | דילוג על ההארכה הקרובה בלבד |
| `button.cello_schedule_tomorrow` · `button.cello_cancel_tomorrow` | אישור הפעלה למחר או ביטול התזמון |
| `sensor.cello_active_sessions` | מספר החניות הפתוחות בכל החשבון. המאפיין `sessions` כולל את פירוט החניות |
| `select.cello_vehicle` · `select.cello_city` · `select.cello_zone` | בחירת רכב ומיקום |
| `sensor.cello_tariff` | במאפיין `schedules` מופיעים ימים, שעות, קטגוריות, מחירים וזמנים מרביים. `active_rate` מכיל התאמה לפי מזהה התעריף של החניה הנוכחית אם זמין |
| `binary_sensor.cello_stop_pending` | ממתינה בקשת סיום לחניה מסוימת |
| `button.cello_confirm_stop` · `button.cello_cancel_stop` | אישור נפרד לסיום או ביטול הבקשה |
| `sensor.cello_last_verification` | מצב האימות האחרון, עם הפעולה, הרכב ושעת הבדיקה במאפיינים |
| `button.cello_refresh` | עדכון מיידי |

**הסיכום היומי** מחבר את החיובים מדוח החניות שהסתיימו היום ואת אומדן העלות של החניה הפעילה מאז חצות בישראל. משך החניה היומי כולל רק זמן מהיום. האומדן מבוסס על הזמן שחלף ועל תעריף שעתי פשוט. אם התעריף מורכב או הדוח חסר, נתון שלא ניתן לחשב מוצג בקו מפריד. דוח Cello עשוי להתעדכן באיחור.

### הארכה אוטומטית והפעלה למחר

**המתג כבוי כברירת מחדל. הפעלתו מאשרת הארכות בתשלום גם ללא תגובה.** בחרו רכב והפעילו את המתג מאותו משתמש Home Assistant שמחובר לטלפון אחד עם פעולת `notify.mobile_app_…` זמינה. המתג נשאר משויך לרכב גם בחניות הבאות. להחלפת רכב כבו אותו, בחרו רכב אחר והפעילו שוב.

- כשיש חניה פעילה שניתן להאריך, הרכיב שואל בטלפון 30 דקות לפני הסיום. בתשובת כן או בהיעדר תגובה, הוא מבקש הארכה 5 דקות לפני הסיום. בחירה שלא להאריך משאירה את החניה בתוקף עד סיומה ואת המתג פעיל לפעם הבאה.
- אם החניה מגיעה לסוף שעות התשלום, הרכיב מודיע על כך. כשידוע מועד הפתיחה למחר, תוכלו לאשר בטלפון או בלוח הפעלה חד־פעמית בתשלום לאותו רכב ואזור. **ללא אישור מפורש לא תתחיל חניה חדשה.** אם הרכב זז, בטלו את התזמון לפני ההפעלה.
- הרכיב בודק את החניה והתעריף מחדש לפני הפעולה. בחגים ובערבי חג, בתעריף לא ברור או בכשל בשליחת שאלת ההארכה, נדרשת בדיקה ידנית. אין ניסיון חיוב חוזר אוטומטי אחרי כישלון. בדקו את השילוט ואת תוצאת האימות מול Cello.

**התזכורת הרגילה** חלה על חניות שההארכה האוטומטית אינה מטפלת בהן. כברירת מחדל, 15 דקות לפני הסיום מתקבלת התראה ב־Home Assistant ונוצר אירוע `cello_expiring_soon`. אפשר להגדיר 1–60 דקות. ההגדרה אינה משנה את זמני ההארכה האוטומטית. ניתוק מהשרת או מהרשת עלול לעכב התראות ופעולות.

### פעולות לאוטומציות

אפשר לבדוק פעולות דרך כלי הפיתוח. כאשר כמה חשבונות טעונים, ציינו `config_entry_id`. פעולות קריאה מחזירות תשובה, ובאוטומציות יש להגדיר `response_variable`.

```yaml
- action: cello.get_parking
  response_variable: parking
- action: cello.get_locations
  response_variable: locations
```

* `cello.get_parking` מרעננת את המצב ומחזירה `vehicles` ו־`sessions`.
* `cello.get_locations` מחזירה ערים, או את האזורים בעיר לפי `city_id`. בסוגריים המרובעים בבוררים מופיעים המזהים הפנימיים. המספר המופיע בשלט עשוי להיות שונה.
* `cello.get_tariffs` מחזירה תעריפים לפי הבחירה או צמד המזהים `city_id` ו־`zone_id`. בדקו את סוג התעריף, הזכאות והשילוט במקום. `cello.public_tariffs` קוראת בנפרד את [המחירון הציבורי](https://www.cello-app.com/prices/) ומחזירה שמות ערים, או את פרטי העיר לפי השם המדויק בשדה `city`.
* `cello.start_parking` מפעילה חניה לרכב ולמיקום שנבחרו. ניתן להעביר מספר רישוי כמחרוזת בשדה `vehicle` וכן שני מזהי מיקום יחד.
* `cello.extend_parking` מבקשת הארכה לחניה קיימת. הרכיב מוודא ששעת הסיום נדחתה. הוא אינו מסיים ומפעיל מחדש את החניה.
* `cello.request_stop` פותחת בקשה מקומית בלבד. לסיום בפועל אותו משתמש מחובר חייב ללחוץ על **אישור סיום חניה** בתוך 60 שניות. האישור חד־פעמי וקשור לרכב, למיקום, למזהה החניה ולזמני ההתחלה והסיום. אם החניה השתנתה, הבקשה נפסלת. **ביטול בקשת הסיום** משאיר את החניה פעילה. אין שירות לסיום ישיר ואין אפשרות לבטל בדיעבד חיוב קיים.
* בהארכה ובבקשת סיום אפשר לציין `vehicle` ו־`session_id` כדי להגביל את הפעולה לחניה מסוימת. השאירו את אישור הסיום ללחיצה אישית. אל תחברו את כפתור האישור לאוטומציות או לתסריטים.

כל שינוי דורש `confirm: true`. אם Cello מבקשת אישור נוסף להפעלה או להארכה, הרכיב בודק בשני המקורות שמצב החניה טרם השתנה. רק המשתמש שיזם את הפעולה יכול לקרוא את ההצעה ולאשר אותה בתוך 90 שניות. בלוח לחצו על הצגת ההצעה, בדקו את התנאים והזינו בשדה `text.cello_offer_reference` את ששת התווים שמופיעים בהודעת הרכיב. זהו סימן מקומי חד־פעמי. אין להזין קוד SMS בשדה הזה. הזנת הסימן רק מאפשרת את כפתור האישור. אשרו את ההצעה בלחיצה נפרדת או בטלו אותה. גם שימוש ב־`accept_confirmation: true` בכלי הפיתוח דורש הזנה מוקדמת של הסימן, מאותו משתמש ובאותו הקשר. אוטומציות אינן יכולות לאשר הצעות.

### אימות כל שינוי

לאחר שליחת פעולת חניה הרכיב קורא מחדש את רשימת החניות ואת מצב החשבון שמוצג באפליקציה. הוא משווה את הרכב, מזהה החניה, העיר, האזור וזמני החניה בשתי התשובות. בהפעלה נדרשת חניה פתוחה במיקום שנבחר, בהארכה נדרשת שעת סיום מאוחרת יותר לאותו מזהה חניה ועם אותו מועד התחלה, ובסיום נדרשת הסרת החניה משתי הרשימות.

אירוע `cello_parking_result` מדווח על תוצאת הבדיקה בשדה `status`. רק הערך `verified` מעיד שהמצב המבוקש אומת. `unverified` מציין שהמצב לא אומת, גם אם ייתכן שהפעולה נקלטה. אם לא התקבל אישור לשינוי, בדקו את החניה לפני פעולה נוספת. הרכיב חוסם בקשה זהה למשך דקה אחרי הצלחה, ומונע ניסיון חוזר מיידי במקרה של תוצאה לא ודאית.

## Development

The test suite uses synthetic accounts and mocked parking requests. It includes a Home Assistant bootstrap test with the real configuration flow and action registry. Use Python 3.13 in a virtual environment.

```sh
python -m pip install -r requirements_dev.txt
python -m pytest -q
ruff check custom_components scripts tests
```

HACS installs only `custom_components/cello`. Keep a private copy of the client registration value for future setup. This integration is independent of Cello and uses an unofficial interface that may change.
