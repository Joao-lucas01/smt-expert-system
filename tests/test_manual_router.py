import pytest

from services import manual_router
from services.manual_router import ManualDescriptor, detect_target_manuals, normalize_text

PDF = b"%PDF-1.7\n%fake manual\n"

SAKI = ManualDescriptor(1, "saki_3si.pdf", "SAKI 3Si-LD2", "SPI", "SAKI", "3Si-LD2",
                        ("saki", "3si", "3si-ld2", "spi", "pasta"))
KOHYOUNG = ManualDescriptor(2, "ky_zenith.pdf", "Koh Young Zenith", "AOI", "Koh Young", "Zenith", ("ksmart",))
OMRON = ManualDescriptor(3, "omron_vt.pdf", "Omron VT-S730", "AOI", "Omron", "VT-S730", ())
OVEN = ManualDescriptor(4, "heller.pdf", "Heller 1913 MK5", "REFLOW", "Heller", "1913 MK5", ())
PRINTER = ManualDescriptor(5, "dek.pdf", "DEK Horizon", "STENCIL_PRINTER", "DEK", "Horizon 03iX", ())
GENERAL = ManualDescriptor(6, "ipc.pdf", "IPC-A-610", "GERAL", None, None, ("ipc",))
CATALOG = [SAKI, KOHYOUNG, OMRON, OVEN, PRINTER, GENERAL]


class TestDetectTargetManuals:
    @pytest.mark.parametrize("query", [
        "Como calibrar a SAKI?",
        "Erro de altura na 3Si-LD2",
        "erro na 3si ld2 hoje",
        "Como limpar a câmera da 3SILD2",
    ])
    def test_routes_saki_by_name_or_model(self, query):
        selected, reason = detect_target_manuals(query, CATALOG)
        assert selected == [SAKI]
        assert "SAKI 3Si-LD2" in reason

    def test_manufacturer_with_spaces_and_compact_form(self):
        assert detect_target_manuals("Falha na kohyoung", CATALOG)[0] == [KOHYOUNG]
        assert detect_target_manuals("Falha na Koh Young", CATALOG)[0] == [KOHYOUNG]

    def test_specific_match_suppresses_generic_category_match(self):
        selected, _ = detect_target_manuals("A AOI Koh Young está com falso chamado", CATALOG)
        assert selected == [KOHYOUNG]

    def test_generic_category_returns_all_of_that_station(self):
        selected, reason = detect_target_manuals("Como ajustar a iluminação da AOI?", CATALOG)
        assert selected == [KOHYOUNG, OMRON]
        assert "categoria" in reason

    @pytest.mark.parametrize("query, expected", [
        ("Perfil térmico do forno está instável", OVEN),
        ("Como trocar o rodo do stencil?", PRINTER),
        ("estêncil entupido", PRINTER),
    ])
    def test_station_keywords_in_portuguese_without_accents(self, query, expected):
        assert detect_target_manuals(query, CATALOG)[0] == [expected]

    def test_multiple_equipment_in_one_question(self):
        selected, _ = detect_target_manuals("Comparar o volume da SAKI com o defeito na Omron", CATALOG)
        assert selected == [SAKI, OMRON]

    def test_no_equipment_identified_returns_empty_list(self):
        selected, reason = detect_target_manuals("Qual o torque recomendado?", CATALOG)
        assert selected == []
        assert "Selecione" in reason

    def test_general_manuals_are_not_auto_routed_by_category(self):
        assert detect_target_manuals("procedimento geral", CATALOG)[0] == []
        assert detect_target_manuals("critério IPC para solda", CATALOG)[0] == [GENERAL]

    def test_short_substrings_do_not_match_inside_words(self):
        # "spi" não deve casar dentro de "inspiração"; "dek" não casa em "dekoração"
        assert detect_target_manuals("inspiração para dekoração", CATALOG)[0] == []

    def test_empty_query(self):
        assert detect_target_manuals("   ", CATALOG)[0] == []

    def test_accepts_orm_like_objects_with_comma_aliases(self):
        class Row:
            equipment_name, station_category, manufacturer, model = "Forno X", "REFLOW", None, None
            aliases, filename = "zona 7, nitrogenio", "x.pdf"

        row = Row()
        assert detect_target_manuals("vazão de nitrogênio", [row])[0] == [row]


def test_normalize_text():
    assert normalize_text("Inspeção 3Si-LD2 / Koh_Young") == "inspecao 3si ld2 koh young"


class TestCatalog:
    def test_register_and_load_bytes_from_database(self, tmp_path):
        manual = manual_router.register_manual(
            "../../etc/Manual SAKI.pdf", PDF, "SAKI 3Si-LD2", "SPI", "admin",
            manufacturer="SAKI", model="3Si-LD2", aliases="saki, 3si-ld2", manuals_dir=tmp_path,
        )
        assert manual.filename == "Manual SAKI.pdf"
        assert manual.aliases == ("saki", "3si-ld2")
        assert manual_router.load_manual_bytes(manual) == PDF
        listed = manual_router.list_manuals()
        assert [m.filename for m in listed] == ["Manual SAKI.pdf"]
        assert detect_target_manuals("calibração da saki", listed)[0] == listed

    def test_register_validates_input(self):
        with pytest.raises(ValueError, match="PDF"):
            manual_router.register_manual("a.pdf", b"not a pdf", "X", "SPI", "admin")
        with pytest.raises(ValueError, match="Categoria"):
            manual_router.register_manual("a.pdf", PDF, "X", "FOO", "admin")
        with pytest.raises(ValueError, match=".pdf"):
            manual_router.register_manual("a.exe", PDF, "X", "SPI", "admin")

    def test_sync_from_disk_registers_new_pdfs_with_inferred_metadata(self, tmp_path):
        (tmp_path / "SAKI_3Si-LD2_SPI_Manual.pdf").write_bytes(PDF)
        (tmp_path / "Heller_Reflow_Forno.pdf").write_bytes(PDF)
        (tmp_path / "notes.txt").write_text("ignore")

        registered = manual_router.sync_manuals_from_disk(tmp_path)
        assert sorted(registered) == ["Heller_Reflow_Forno.pdf", "SAKI_3Si-LD2_SPI_Manual.pdf"]
        assert manual_router.sync_manuals_from_disk(tmp_path) == []

        catalog = {m.filename: m for m in manual_router.list_manuals()}
        saki = catalog["SAKI_3Si-LD2_SPI_Manual.pdf"]
        assert saki.station_category == "SPI"
        assert saki.manufacturer == "SAKI"
        assert catalog["Heller_Reflow_Forno.pdf"].station_category == "REFLOW"
        assert manual_router.load_manual_bytes(saki, manuals_dir=tmp_path) == PDF

    def test_disk_path_outside_manuals_dir_is_refused(self, tmp_path):
        outside = tmp_path / "outside.pdf"
        outside.write_bytes(PDF)
        manuals_dir = tmp_path / "manuals"
        manuals_dir.mkdir()
        from database.connection import session_scope
        from database.repositories import ManualRepository

        with session_scope() as session:
            manual_id = ManualRepository(session).upsert(
                "outside.pdf", equipment_name="X", station_category="GERAL", storage_path=str(outside)
            ).id
        with pytest.raises(FileNotFoundError):
            manual_router.load_manual_bytes(manual_id, manuals_dir=manuals_dir)

    def test_delete_manual(self):
        manual = manual_router.register_manual("a.pdf", PDF, "X", "SPI", "admin")
        assert manual_router.delete_manual(manual.id, "admin")
        assert manual_router.list_manuals() == []


class TestResolveWithConversationMemory:
    def test_explicit_machine_wins_over_active_equipment(self):
        selected, _, inherited = manual_router.resolve_target_manuals("Como calibrar a SAKI?", CATALOG, ["heller.pdf"])
        assert selected == [SAKI] and inherited is False

    def test_follow_up_inherits_active_equipment(self):
        selected, reason, inherited = manual_router.resolve_target_manuals(
            "e qual o alcance em milímetros do robô?", CATALOG, ["heller.pdf"]
        )
        assert selected == [OVEN] and inherited is True
        assert "Heller" in reason

    def test_no_machine_and_no_active_equipment_asks_for_selection(self):
        selected, reason, inherited = manual_router.resolve_target_manuals("e o alcance?", CATALOG, [])
        assert selected == [] and inherited is False
        assert "manualmente" in reason

    def test_stale_active_filename_is_ignored(self):
        selected, _, inherited = manual_router.resolve_target_manuals("e o alcance?", CATALOG, ["removido.pdf"])
        assert selected == [] and inherited is False
