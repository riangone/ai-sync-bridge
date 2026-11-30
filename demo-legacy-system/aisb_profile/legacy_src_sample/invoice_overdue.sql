-- 請求の延滞判定(デモ用の架空ソース)。夜間バッチで実行
UPDATE invoices
   SET Status = '延滞'
 WHERE Status = '未払い'
   AND DueDate < CURRENT_DATE - 7;   -- 期日から 7 日の猶予
