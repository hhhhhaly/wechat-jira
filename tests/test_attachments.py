from types import SimpleNamespace
from pathlib import Path
import zipfile

from app.wechat_connector import WeChatConnector


def test_cached_attachment_does_not_overwrite_read_only_target(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.wechat_connector.get_settings",
        lambda: SimpleNamespace(attachment_storage_dir=str(tmp_path)),
    )
    connector = object.__new__(WeChatConnector)
    attachment = SimpleNamespace(id=13, file_name="report.xlsx")
    target = tmp_path / "attachment_13_report.xlsx"
    def workbook(path, marker):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("xl/workbook.xml", f"<workbook>{marker}</workbook>")

    workbook(target, "old")
    target.chmod(0o444)

    same_source = tmp_path / "same.xlsx"
    same_source.write_bytes(target.read_bytes())
    assert connector._copy_cached_attachment(attachment, same_source) == str(target)

    new_source = tmp_path / "new.xlsx"
    workbook(new_source, "new")
    copied = connector._copy_cached_attachment(attachment, new_source)
    assert copied != str(target)
    assert "attachment_13_" in copied
    assert Path(copied).read_bytes() == new_source.read_bytes()
    target.chmod(0o666)


def test_enterprise_media_scan_covers_image_and_file_bubbles():
    assert WeChatConnector._is_media_card_class("mmui::ChatImageItemView")
    assert WeChatConnector._is_media_card_class("mmui::ChatFileItemView")
    assert WeChatConnector._is_media_card_class("mmui::ChatBubbleReferItemView")
    assert not WeChatConnector._is_media_card_class("mmui::ChatTextItemView")


class _FakeControl:
    def __init__(self, name="", class_name="", children=None):
        self.Name = name
        self.ClassName = class_name
        self._children = children or []
        self.clicked = False

    def GetChildren(self):
        return self._children

    def Click(self):
        self.clicked = True


def test_enterprise_media_card_requires_exact_filename_match():
    card = _FakeControl(
        class_name="mmui::ChatFileItemView",
        children=[_FakeControl(name="企业微信截图_17884063851392.png")],
    )
    assert WeChatConnector._media_card_matches_file(card, "企业微信截图_17884063851392.png")
    assert not WeChatConnector._media_card_matches_file(card, "另一个截图.png")


def test_preview_action_clicks_button_inside_preview_window():
    download = _FakeControl(name="下载文件", class_name="Button")
    root = _FakeControl(children=[_FakeControl(class_name="PreviewWindow", children=[download])])
    assert WeChatConnector._click_preview_action(root)
    assert download.clicked


def test_enterprise_type_33_card_skips_native_image_decryption_path():
    assert WeChatConnector._is_enterprise_file_card({"content": "<appmsg><type>33</type></appmsg>"})
    assert not WeChatConnector._is_enterprise_file_card({"content": "<appmsg><type>3</type></appmsg>"})


def test_office_card_rejects_png_thumbnail_disguised_as_xlsx(tmp_path):
    thumbnail = tmp_path / "thumbnail.png"
    thumbnail.write_bytes(b"\x89PNG\r\n\x1a\nnot-a-workbook")
    workbook = tmp_path / "report.xlsx"
    with zipfile.ZipFile(workbook, "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")

    assert not WeChatConnector._attachment_file_matches_name(str(thumbnail), "report.xlsx")
    assert WeChatConnector._attachment_file_matches_name(str(workbook), "report.xlsx")


def test_card_with_human_text_is_ingested_without_media():
    raw = {
        "type": "文件/链接/卡片",
        "content": "25984981913912260@openim:\n<msg><appmsg><title><![CDATA[@胡蓉 这个料号可能需要你单独帮忙推送一下]]></title></appmsg></msg>",
    }
    assert WeChatConnector._card_text_content(raw) == "@胡蓉 这个料号可能需要你单独帮忙推送一下"


def test_filename_only_card_is_not_treated_as_text():
    raw = {
        "type": "文件/链接/卡片",
        "content": "wxid_x:\n<msg><appmsg><title>9.1.xlsx</title></appmsg></msg>",
    }
    assert WeChatConnector._card_text_content(raw) == ""
