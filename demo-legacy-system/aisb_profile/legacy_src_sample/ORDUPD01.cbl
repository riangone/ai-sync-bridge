      * 受注ステータス更新バッチ (デモ用の架空ソース)
       IDENTIFICATION DIVISION.
       PROGRAM-ID. ORDUPD01.
       PROCEDURE DIVISION.
      * 製造指示が出たら Status を 製造中 にする
           IF WK-SEIZO-FLG = '1'
              MOVE '製造中' TO Status
           END-IF.
      * 取消伝票(DEN-KBN=9)は キャンセル 扱い。物理削除はしない
           IF DEN-KBN = '9'
              MOVE 'キャンセル' TO Status
           END-IF.
