-- MySQL 8, integrated Feige production cluster only. Execute in a fresh
-- mysql batch session (without --force). The caller owns BEGIN and COMMIT.
-- Role codes are unique across JBM. Scope the grants and all subsequent
-- membership assignments by app. This file never assigns roles to users.
CREATE TEMPORARY TABLE invite_guard (ok TINYINT NOT NULL CHECK (ok = 1));
CREATE TEMPORARY TABLE invite_roles (
  id BIGINT PRIMARY KEY, code VARCHAR(32) UNIQUE, label VARCHAR(64)
);
INSERT INTO invite_roles VALUES
  (2026121600000101,'iot_viewer','飞鸽组织成员'),
  (2026121600000102,'iot_admin','飞鸽组织管理员');
INSERT INTO invite_guard SELECT COUNT(*)=2 FROM base_app WHERE status=1 AND
  ((app_id=1636962232823 AND app_name_en='tpm') OR
   (app_id=1805188141576134658 AND app_name_en='smart-building-web'));

-- Refuse conflicting roles, disabled definitions or orphaned grants.
SELECT role_id,role_code FROM base_role
 WHERE role_id IN (2026121600000101,2026121600000102)
    OR role_code IN ('iot_viewer','iot_admin') FOR UPDATE;
INSERT INTO invite_guard SELECT COUNT(*)=0 FROM base_role r
 JOIN invite_roles i ON r.role_id=i.id OR r.role_code=i.code
 WHERE NOT (r.role_id=i.id AND r.role_code=i.code AND r.status <=> 1 AND r.app_id IS NULL);
INSERT INTO invite_guard SELECT COUNT(*)=0 FROM invite_roles i
 LEFT JOIN base_role r ON r.role_id=i.id
 WHERE r.role_id IS NULL AND (
    EXISTS (SELECT 1 FROM base_role_user ru WHERE ru.role_id=i.id) OR
    EXISTS (SELECT 1 FROM base_authority_role ar WHERE ar.role_id=i.id));

CREATE TEMPORARY TABLE invite_grants (
  role_id BIGINT, app_id BIGINT, authority_id BIGINT,
  PRIMARY KEY(role_id,app_id,authority_id)
);
INSERT INTO invite_grants
 SELECT i.id,a.app_id,a.authority_id FROM base_authority a CROSS JOIN invite_roles i
 WHERE a.app_id IN (1636962232823,1805188141576134658) AND a.status=1
 AND (a.authority='ACTION_iot.platform.read'
   OR a.authority IN (
       IF(a.app_id=1636962232823,'MENU_iot_app_resources','MENU_iot_resources'),
       IF(a.app_id=1636962232823,'MENU_iot_app_console','MENU_iot_console'),
       IF(a.app_id=1636962232823,'MENU_iot_app_streetlights','MENU_iot_streetlights'))
   OR (i.code='iot_admin' AND a.authority IN (
       'ACTION_iot.platform.operate','ACTION_iot.platform.admin',
       IF(a.app_id=1636962232823,'MENU_iot_app_operations','MENU_iot_operations'))));
INSERT INTO invite_guard SELECT COUNT(*)=4 FROM (
 SELECT g.role_id,g.app_id FROM invite_grants g JOIN base_authority a ON a.authority_id=g.authority_id
 GROUP BY g.role_id,g.app_id
 HAVING COUNT(*)=IF(g.role_id=2026121600000101,4,7) AND COUNT(*)=COUNT(DISTINCT a.authority)
) checked_grants;
INSERT INTO invite_guard SELECT COUNT(*)=0 FROM base_authority_role a
 JOIN invite_roles i ON i.id=a.role_id
 LEFT JOIN invite_grants g ON g.role_id=a.role_id AND g.app_id=a.app_id AND g.authority_id=a.authority_id
 WHERE g.role_id IS NULL OR a.expire_time IS NOT NULL;

INSERT INTO base_role(role_id,role_code,role_name,status,create_time,update_time)
 SELECT i.id,i.code,i.label,1,NOW(),NOW() FROM invite_roles i
 LEFT JOIN base_role r ON r.role_id=i.id WHERE r.role_id IS NULL;
SELECT 'created_roles',ROW_COUNT();
INSERT INTO base_authority_role(role_id,authority_id,app_id,create_time,update_time)
 SELECT g.role_id,g.authority_id,g.app_id,NOW(),NOW() FROM invite_grants g
 LEFT JOIN base_authority_role a ON a.role_id=g.role_id AND a.authority_id=g.authority_id AND a.app_id=g.app_id
 WHERE a.role_id IS NULL;
SELECT 'created_grants',ROW_COUNT();
INSERT INTO invite_guard SELECT COUNT(*)=22 FROM base_authority_role a
 JOIN invite_roles i ON i.id=a.role_id;
