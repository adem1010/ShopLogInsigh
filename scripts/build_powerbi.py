#!/usr/bin/env python3
"""Generate the ShopLog Insight Power BI dashboard as a Power BI Project (.pbip).

    python scripts/export_powerbi.py     # 1. export the logs from Elasticsearch to data/powerbi/*.csv
    python scripts/build_powerbi.py      # 2. (re)generate powerbi/ShopLog.pbip
    -> open powerbi/ShopLog.pbip in Power BI Desktop, then "Actualiser" to load the data.

Output (text files, versionable):
  powerbi/ShopLog.pbip
  powerbi/ShopLog.SemanticModel/   TMDL star schema: 7 dimensions (Dim_*), 6 fact tables (Fait_*),
                                   29 DAX measures, staging queries, parameter DossierDonnees
  powerbi/ShopLog.Report/          4 pages: Vue d'ensemble, Ventes & paiements,
                                   Erreurs & performance, Clients & fraude + custom theme
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "ShopLog"
PBI_BIN = Path("/mnt/c/Program Files/Microsoft Power BI Desktop/bin")
BASE_THEME = "CY26SU08"

# --------------------------------------------------------------------------------------
# Design
# --------------------------------------------------------------------------------------
NAVY = "#0F1B3D"
ACCENT = "#2563EB"
PAGE_BG = "#F1F4F9"
BORDER = "#E2E8F0"
TEXT = "#1E293B"
MUTED = "#64748B"
PALETTE = ["#2563EB", "#14B8A6", "#F59E0B", "#EF4444", "#8B5CF6",
           "#0EA5E9", "#EC4899", "#84CC16", "#F97316", "#64748B"]

LEVEL_COLORS = {"INFO": "#2563EB", "WARNING": "#F59E0B", "ERROR": "#EF4444", "CRITICAL": "#7F1D1D"}
SORTED_BY_VALUE = {"clusteredBarChart", "clusteredColumnChart", "funnel"}

THEME = {
    "name": "ShopLog Insight",
    "dataColors": PALETTE,
    "foreground": TEXT,
    "foregroundNeutralSecondary": MUTED,
    "background": "#FFFFFF",
    "backgroundLight": PAGE_BG,
    "tableAccent": ACCENT,
    "good": "#16A34A", "neutral": "#F59E0B", "bad": "#DC2626",
    "maximum": ACCENT, "center": "#93C5FD", "minimum": "#EFF6FF",
    "textClasses": {
        "callout": {"fontSize": 24, "fontFace": "Segoe UI Semibold", "color": NAVY},
        "title": {"fontSize": 11, "fontFace": "Segoe UI Semibold", "color": TEXT},
        "header": {"fontSize": 11, "fontFace": "Segoe UI Semibold", "color": TEXT},
        "label": {"fontSize": 9, "fontFace": "Segoe UI", "color": MUTED},
    },
    "visualStyles": {
        "*": {"*": {
            "background": [{"show": True, "color": {"solid": {"color": "#FFFFFF"}}, "transparency": 0}],
            "border": [{"show": True, "color": {"solid": {"color": BORDER}}, "radius": 10}],
            "dropShadow": [{"show": True, "preset": "BottomRight", "color": {"solid": {"color": "#94A3B8"}},
                            "transparency": 85}],
            "padding": [{"top": 10, "bottom": 10, "left": 12, "right": 12}],
            "title": [{"show": True, "fontColor": {"solid": {"color": TEXT}}, "fontSize": 11,
                       "fontFamily": "Segoe UI Semibold"}],
            "visualHeader": [{"show": False}],
        }},
        "page": {"*": {
            "background": [{"color": {"solid": {"color": PAGE_BG}}, "transparency": 0}],
            "outspace": [{"color": {"solid": {"color": PAGE_BG}}, "transparency": 0}],
        }},
        "card": {"*": {
            "labels": [{"color": {"solid": {"color": NAVY}}, "fontSize": 24, "fontFamily": "Segoe UI Semibold"}],
            "categoryLabels": [{"show": True, "color": {"solid": {"color": MUTED}}, "fontSize": 10}],
        }},
        "slicer": {"*": {
            "header": [{"fontColor": {"solid": {"color": MUTED}}, "textSize": 9}],
        }},
        "tableEx": {"*": {
            "columnHeaders": [{"fontColor": {"solid": {"color": "#FFFFFF"}},
                               "backColor": {"solid": {"color": NAVY}}, "fontFamily": "Segoe UI Semibold"}],
            "values": [{"backColorSecondary": {"solid": {"color": "#F8FAFC"}}}],
        }},
        "textbox": {"*": {
            "border": [{"show": False}],
            "dropShadow": [{"show": False}],
        }},
    },
}

# --------------------------------------------------------------------------------------
# Semantic model: star schema (bottom-up: one data mart per business process,
# integrated through conformed dimensions)
# --------------------------------------------------------------------------------------
# CSV column -> (model column, TMDL dataType, M type, formatString)
LOG_COLUMNS = [
    ("@timestamp", "Horodatage", "dateTime", "type datetime", "dd/mm/yyyy hh:nn:ss"),
    ("level", "Niveau", "string", "type text", None),
    ("service", "Service", "string", "type text", None),
    ("log_type", "Type de log", "string", "type text", None),
    ("message", "Message", "string", "type text", None),
    ("trace_id", "Trace", "string", "type text", None),
    ("order_id", "Commande", "string", "type text", None),
    ("user_id", "Utilisateur", "string", "type text", None),
    ("amount", "Montant", "double", "type number", "#,##0.00 €"),
    ("payment_method", "Moyen de paiement", "string", "type text", None),
    ("status", "Statut", "string", "type text", None),
    ("http_status", "Code HTTP", "int64", "Int64.Type", "0"),
    ("endpoint", "Endpoint", "string", "type text", None),
    ("product_id", "Produit", "string", "type text", None),
    ("error_code", "Code erreur", "string", "type text", None),
    ("session_id", "Session", "string", "type text", None),
    ("event", "Événement", "string", "type text", None),
    ("client_ip", "IP client", "string", "type text", None),
    ("response_time_ms", "Temps de réponse (ms)", "double", "type number", "#,##0"),
    ("db_latency_ms", "Latence BDD (ms)", "double", "type number", "#,##0"),
    ("reason", "Motif fraude", "string", "type text", None),
    ("risk_score", "Score de risque", "int64", "Int64.Type", "0"),
    ("file_id", "Import", "string", "type text", None),
    ("geo.country_name", "Pays", "string", "type text", None),
    ("geo.city_name", "Ville", "string", "type text", None),
    ("geo.latitude", "Latitude", "double", "type number", None),
    ("geo.longitude", "Longitude", "double", "type number", None),
]
REJECT_COLUMNS = [
    ("@timestamp", "Horodatage", "dateTime", "type datetime", "dd/mm/yyyy hh:nn:ss"),
    ("file_id", "Import", "string", "type text", None),
    ("raw", "Ligne brute", "string", "type text", None),
    ("reject_reason", "Motif de rejet", "string", "type text", None),
    ("tags", "Tags", "string", "type text", None),
]
# model column -> (dataType, formatString)
COLTYPE = {c[1]: (c[2], c[4]) for c in LOG_COLUMNS + REJECT_COLUMNS}
COLTYPE |= {"Date": ("dateTime", "dd/mm/yyyy"), "Heure": ("int64", "0")}

# -- dimensions (key column first) -----------------------------------------------------
DIMENSIONS = {
    "Dim_Date": {
        "key": "Date",
        "columns": [("Date", "dateTime", "dd/mm/yyyy"), ("Année", "int64", "0"), ("Mois", "int64", "0"),
                    ("Nom du mois", "string", None), ("Jour", "int64", "0"),
                    ("Jour de la semaine", "string", None), ("Num jour semaine", "int64", "0")],
        "sort": {"Nom du mois": "Mois", "Jour de la semaine": "Num jour semaine"},
        "hidden": ["Num jour semaine"],
        "m": """let
    Dates = Staging_Logs[Date],
    Debut = List.Min(List.RemoveNulls(Dates)),
    Fin = List.Max(List.RemoveNulls(Dates)),
    Liste = List.Dates(Debut, Duration.Days(Fin - Debut) + 1, #duration(1, 0, 0, 0)),
    Base = Table.FromList(Liste, Splitter.SplitByNothing(), type table [Date = date]),
    Annee = Table.AddColumn(Base, "Année", each Date.Year([Date]), Int64.Type),
    Mois = Table.AddColumn(Annee, "Mois", each Date.Month([Date]), Int64.Type),
    NomMois = Table.AddColumn(Mois, "Nom du mois", each Date.MonthName([Date], "fr-FR"), type text),
    Jour = Table.AddColumn(NomMois, "Jour", each Date.Day([Date]), Int64.Type),
    NomJour = Table.AddColumn(Jour, "Jour de la semaine", each Date.DayOfWeekName([Date], "fr-FR"), type text),
    NumJour = Table.AddColumn(NomJour, "Num jour semaine", each Date.DayOfWeek([Date], Day.Monday) + 1, Int64.Type)
in
    NumJour""",
    },
    "Dim_Service": {
        "key": "Service",
        "columns": [("Service", "string", None), ("Domaine", "string", None)],
        "m": """let
    Services = Table.Distinct(Table.SelectColumns(Table.SelectRows(Staging_Logs, each [Service] <> null), {"Service"})),
    Domaines = [#"payment-service" = "Paiement", #"order-service" = "Commandes", #"catalog-service" = "Catalogue",
                #"api-gateway" = "Infrastructure", database = "Infrastructure", frontend = "Front-office",
                #"fraud-detector" = "Sécurité"],
    Resultat = Table.AddColumn(Services, "Domaine", each Record.FieldOrDefault(Domaines, [Service], "Autre"), type text)
in
    Resultat""",
    },
    "Dim_Niveau": {
        "key": "Niveau",
        "columns": [("Niveau", "string", None), ("Gravité", "int64", "0"), ("Libellé niveau", "string", None)],
        "sort": {"Niveau": "Gravité"},
        "m": """let
    Resultat = #table(type table [Niveau = text, #"Gravité" = Int64.Type, #"Libellé niveau" = text], {
        {"DEBUG", 0, "Débogage"}, {"INFO", 1, "Information"}, {"WARNING", 2, "Avertissement"},
        {"ERROR", 3, "Erreur"}, {"CRITICAL", 4, "Critique"}})
in
    Resultat""",
    },
    "Dim_TypeLog": {
        "key": "Type de log",
        "columns": [("Type de log", "string", None), ("Processus métier", "string", None)],
        "m": """let
    Resultat = #table(type table [#"Type de log" = text, #"Processus métier" = text], {
        {"transaction", "Ventes et paiements"}, {"error", "Incidents applicatifs"},
        {"performance", "Performance technique"}, {"user_activity", "Parcours client"}, {"fraud", "Fraude"}})
in
    Resultat""",
    },
    "Dim_Paiement": {
        "key": "Moyen de paiement",
        "columns": [("Moyen de paiement", "string", None), ("Libellé paiement", "string", None)],
        "m": """let
    Moyens = Table.Distinct(Table.SelectColumns(Table.SelectRows(Staging_Logs, each [Moyen de paiement] <> null), {"Moyen de paiement"})),
    Libelles = [card = "Carte bancaire", paypal = "PayPal", apple_pay = "Apple Pay", bank_transfer = "Virement"],
    Resultat = Table.AddColumn(Moyens, "Libellé paiement", each Record.FieldOrDefault(Libelles, [Moyen de paiement], [Moyen de paiement]), type text)
in
    Resultat""",
    },
    "Dim_Pays": {
        "key": "Pays",
        "columns": [("Pays", "string", None)],
        "m": """let
    Resultat = Table.Distinct(Table.SelectColumns(Table.SelectRows(Staging_Logs, each [Pays] <> null), {"Pays"}))
in
    Resultat""",
    },
    "Dim_Endpoint": {
        "key": "Endpoint",
        "columns": [("Endpoint", "string", None)],
        "m": """let
    Resultat = Table.Distinct(Table.SelectColumns(Table.SelectRows(Staging_Logs, each [Endpoint] <> null), {"Endpoint"}))
in
    Resultat""",
    },
}
DIM_KEYS = {spec["key"]: dim for dim, spec in DIMENSIONS.items()}  # fact column -> dimension

# -- facts: (source staging query, log types kept or None, columns) ---------------------
FACTS = {
    "Fait_Logs": ("Staging_Logs", None,
                  ["Horodatage", "Date", "Heure", "Service", "Niveau", "Type de log", "Utilisateur", "Pays",
                   "Message", "Trace", "Import"]),
    "Fait_Transactions": ("Staging_Logs", ["transaction"],
                          ["Horodatage", "Date", "Heure", "Service", "Niveau", "Type de log", "Commande",
                           "Utilisateur", "Montant", "Moyen de paiement", "Statut", "Pays", "Import"]),
    "Fait_Incidents": ("Staging_Logs", ["error", "performance"],
                       ["Horodatage", "Date", "Heure", "Service", "Niveau", "Type de log", "Endpoint", "Code HTTP",
                        "Code erreur", "Produit", "Temps de réponse (ms)", "Latence BDD (ms)", "Message"]),
    "Fait_Activite": ("Staging_Logs", ["user_activity"],
                      ["Horodatage", "Date", "Heure", "Service", "Niveau", "Type de log", "Session", "Utilisateur",
                       "Événement", "Produit", "Pays"]),
    "Fait_Fraude": ("Staging_Logs", ["fraud"],
                    ["Horodatage", "Date", "Service", "Niveau", "Type de log", "IP client", "Utilisateur",
                     "Motif fraude", "Score de risque", "Pays", "Ville"]),
    "Fait_Rejets": ("Staging_Rejets", None, ["Horodatage", "Date", "Import", "Ligne brute", "Motif de rejet"]),
}

TX = "KEEPFILTERS ( Fait_Transactions[Statut] = \"{}\" )"
MEASURES = {
    "Fait_Logs": [
        ("Nb logs", "COUNTROWS ( Fait_Logs )", "#,##0"),
        ("Erreurs", "CALCULATE ( COUNTROWS ( Fait_Logs ), KEEPFILTERS ( Fait_Logs[Niveau] IN { \"ERROR\", \"CRITICAL\" } ) )",
         "#,##0"),
        ("Critiques", "CALCULATE ( COUNTROWS ( Fait_Logs ), KEEPFILTERS ( Fait_Logs[Niveau] = \"CRITICAL\" ) )", "#,##0"),
        ("Taux d'erreur", "DIVIDE ( [Erreurs], [Nb logs] )", "0.0 %"),
        ("Utilisateurs actifs", "DISTINCTCOUNT ( Fait_Logs[Utilisateur] )", "#,##0"),
        ("Utilisateurs géolocalisés",
         "CALCULATE ( DISTINCTCOUNT ( Fait_Logs[Utilisateur] ), KEEPFILTERS ( NOT ISBLANK ( Fait_Logs[Pays] ) ) )",
         "#,##0"),
    ],
    "Fait_Transactions": [
        ("Chiffre d'affaires", "CALCULATE ( SUM ( Fait_Transactions[Montant] ), " + TX.format("success") + " )",
         "#,##0 €"),
        ("Ventes", "CALCULATE ( DISTINCTCOUNT ( Fait_Transactions[Commande] ), " + TX.format("success") + " )", "#,##0"),
        ("Panier moyen", "DIVIDE ( [Chiffre d'affaires], [Ventes] )", "#,##0.00 €"),
        ("Paiements réussis", "CALCULATE ( COUNTROWS ( Fait_Transactions ), " + TX.format("success") + " )", "#,##0"),
        ("Paiements échoués", "CALCULATE ( COUNTROWS ( Fait_Transactions ), " + TX.format("failed") + " )", "#,##0"),
        ("Remboursements", "CALCULATE ( COUNTROWS ( Fait_Transactions ), " + TX.format("refunded") + " )", "#,##0"),
        ("Taux d'échec paiement", "DIVIDE ( [Paiements échoués], [Paiements réussis] + [Paiements échoués] )", "0.0 %"),
    ],
    "Fait_Incidents": [
        ("Erreurs HTTP", "CALCULATE ( COUNTROWS ( Fait_Incidents ), KEEPFILTERS ( NOT ISBLANK ( Fait_Incidents[Code erreur] ) ) )",
         "#,##0"),
        ("Temps de réponse moyen", "AVERAGE ( Fait_Incidents[Temps de réponse (ms)] )", "#,##0 \"ms\""),
        ("Latence BDD moyenne", "AVERAGE ( Fait_Incidents[Latence BDD (ms)] )", "#,##0 \"ms\""),
    ],
    "Fait_Activite": [
        ("Sessions", "DISTINCTCOUNT ( Fait_Activite[Session] )", "#,##0"),
        ("Événements", "COUNTROWS ( Fait_Activite )", "#,##0"),
        ("Vues produit", "CALCULATE ( COUNTROWS ( Fait_Activite ), KEEPFILTERS ( Fait_Activite[Événement] = \"view\" ) )", "#,##0"),
        ("Ajouts panier", "CALCULATE ( COUNTROWS ( Fait_Activite ), KEEPFILTERS ( Fait_Activite[Événement] = \"add_to_cart\" ) )",
         "#,##0"),
        ("Checkouts", "CALCULATE ( COUNTROWS ( Fait_Activite ), KEEPFILTERS ( Fait_Activite[Événement] = \"checkout\" ) )", "#,##0"),
        ("Paniers abandonnés", "CALCULATE ( COUNTROWS ( Fait_Activite ), KEEPFILTERS ( Fait_Activite[Événement] = \"abandon\" ) )",
         "#,##0"),
        ("Taux de conversion", "DIVIDE ( [Checkouts], [Ajouts panier] )", "0.0 %"),
        ("Taux d'abandon panier", "DIVIDE ( [Paniers abandonnés], [Ajouts panier] )", "0.0 %"),
    ],
    "Fait_Fraude": [
        ("Alertes fraude", "COUNTROWS ( Fait_Fraude )", "#,##0"),
        ("Score de risque moyen", "AVERAGE ( Fait_Fraude[Score de risque] )", "0.0"),
        ("Score de risque max", "MAX ( Fait_Fraude[Score de risque] )", "0"),
    ],
    "Fait_Rejets": [("Lignes rejetées", "COUNTROWS ( Fait_Rejets )", "#,##0")],
}


def tmdl_name(name: str) -> str:
    return name if name.replace("_", "").isalnum() else "'" + name.replace("'", "''") + "'"


def staging_query(csv_file: str, columns, extra_steps: str = "", last: str = "Typed") -> str:
    types = ", ".join(f'{{"{c[1]}", {c[3]}}}' for c in columns)
    renames = ", ".join(f'{{"{c[0]}", "{c[1]}"}}' for c in columns)
    return f"""let
    Source = Csv.Document(File.Contents(DossierDonnees & "{csv_file}"), [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),
    Headers = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),
    Kept = Table.SelectColumns(Headers, {{{", ".join(f'"{c[0]}"' for c in columns)}}}, MissingField.UseNull),
    Renamed = Table.RenameColumns(Kept, {{{renames}}}),
    NoEmpty = Table.TransformColumns(Renamed, {{}}, each if _ = "" then null else _),
    Typed = Table.TransformColumnTypes(NoEmpty, {{{types}}}, "en-US"){extra_steps}
in
    {last}"""


DATE_STEPS = """,
    WithDate = Table.AddColumn(Typed, "Date", each DateTime.Date([Horodatage]), type date),
    WithHour = Table.AddColumn(WithDate, "Heure", each Time.Hour([Horodatage]), Int64.Type)"""


def fact_query(source: str, types, columns) -> str:
    cols = ", ".join(f'"{c}"' for c in columns)
    rows = source if not types else \
        f"Table.SelectRows({source}, each List.Contains({{{', '.join(chr(34) + t + chr(34) for t in types)}}}, [Type de log]))"
    return f"""let
    Lignes = {rows},
    Resultat = Table.SelectColumns(Lignes, {{{cols}}})
in
    Resultat"""


def indent_m(m: str) -> list[str]:
    return ["\t\t\t\t" + line for line in m.splitlines()]


def table_tmdl(table: str, columns: list[tuple], measures, m: str, sort=None, hidden=()) -> str:
    out = [f"table {table}", ""]
    for name, dax, fmt in measures:
        out += [f"\tmeasure {tmdl_name(name)} = {dax}", f"\t\tformatString: {fmt}", ""]
    for name, dtype, fmt in columns:
        out += [f"\tcolumn {tmdl_name(name)}", f"\t\tdataType: {dtype}"]
        if fmt:
            out.append(f"\t\tformatString: {fmt}")
        if name in hidden:
            out.append("\t\tisHidden")
        out.append("\t\tsummarizeBy: none")
        out.append(f"\t\tsourceColumn: {name}")
        if sort and name in sort:
            out.append(f"\t\tsortByColumn: {tmdl_name(sort[name])}")
        out.append("")
    out += [f"\tpartition {table} = m", "\t\tmode: import", "\t\tsource ="] + indent_m(m) + [""]
    return "\n".join(out)


def relationships() -> list[tuple[str, str, str]]:
    rels = []
    for fact, (_, _, cols) in FACTS.items():
        for col in cols:
            if col in DIM_KEYS:
                rels.append((fact, col, DIM_KEYS[col]))
    return rels


def write_model(dest: Path, data_dir: str) -> None:
    d = dest / "definition"
    (d / "tables").mkdir(parents=True, exist_ok=True)
    (dest / "definition.pbism").write_text(json.dumps({"version": "4.0", "settings": {}}, indent=2), encoding="utf-8")
    (d / "database.tmdl").write_text("database\n\tcompatibilityLevel: 1600\n", encoding="utf-8")
    tables = list(DIMENSIONS) + list(FACTS)
    order = ["DossierDonnees", "Staging_Logs", "Staging_Rejets"] + tables
    (d / "model.tmdl").write_text(
        "model Model\n\tculture: fr-FR\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
        "\tsourceQueryCulture: fr-FR\n\tdiscourageImplicitMeasures\n\n"
        "\tannotation __PBI_TimeIntelligenceEnabled = 0\n\n"
        f"\tannotation PBI_QueryOrder = {json.dumps(order, ensure_ascii=False)}\n\n"
        + "".join(f"ref table {t}\n" for t in tables), encoding="utf-8")

    folder = data_dir.rstrip("\\") + "\\"
    staging_logs = staging_query("logs.csv", LOG_COLUMNS, DATE_STEPS, last="WithHour")
    staging_rej = staging_query("errors.csv", REJECT_COLUMNS, DATE_STEPS, last="WithHour")
    expr = [f'expression DossierDonnees = "{folder}" meta [IsParameterQuery = true, Type = "Text", '
            'IsParameterQueryRequired = true]', "", "\tannotation PBI_ResultType = Text", ""]
    for name, m in (("Staging_Logs", staging_logs), ("Staging_Rejets", staging_rej)):
        expr += [f"expression {name} =", *["\t\t" + line for line in m.splitlines()], "",
                 "\tannotation PBI_ResultType = Table", "", "\tannotation PBI_NavigationStepName = Navigation", ""]
    (d / "expressions.tmdl").write_text("\n".join(expr), encoding="utf-8")

    for dim, spec in DIMENSIONS.items():
        (d / "tables" / f"{dim}.tmdl").write_text(
            table_tmdl(dim, spec["columns"], [], spec["m"], spec.get("sort"), spec.get("hidden", ())), encoding="utf-8")
    for fact, (source, types, cols) in FACTS.items():
        columns = [(c, *COLTYPE[c]) for c in cols]
        hidden = [c for c in cols if c in DIM_KEYS]  # foreign keys: analyse through the dimensions
        (d / "tables" / f"{fact}.tmdl").write_text(
            table_tmdl(fact, columns, MEASURES.get(fact, []), fact_query(source, types, cols), hidden=hidden),
            encoding="utf-8")

    rel = []
    for fact, col, dim in relationships():
        rel += [f"relationship {uuid.uuid5(uuid.NAMESPACE_URL, fact + col)}",
                f"\tfromColumn: {fact}.{tmdl_name(col)}", f"\ttoColumn: {dim}.{tmdl_name(col)}", ""]
    (d / "relationships.tmdl").write_text("\n".join(rel), encoding="utf-8")


# --------------------------------------------------------------------------------------
# Report (PBIR-legacy report.json)
# --------------------------------------------------------------------------------------
MEASURE_TABLE = {name: table for table, ms in MEASURES.items() for name, _, _ in ms}
ALIAS = {t: f"t{i}" for i, t in enumerate(list(DIMENSIONS) + list(FACTS))}


def lit(value) -> dict:
    if isinstance(value, bool):
        v = "true" if value else "false"
    elif isinstance(value, (int, float)):
        v = f"{value}D"
    else:
        v = "'" + str(value).replace("'", "''") + "'"
    return {"expr": {"Literal": {"Value": v}}}


def color(hex_: str) -> dict:
    return {"solid": {"color": lit(hex_)}}


def obj(**props) -> list:
    return [{"properties": {k: (color(v[1:]) if isinstance(v, str) and v.startswith("@#") else lit(v))
                            for k, v in props.items()}}]


def colors_by_value(ref: str, mapping: dict[str, str]) -> list:
    """dataPoint entries giving a fixed colour to each value of a category / series column ("Table.Column")."""
    table, column = ref.split(".", 1)
    return [{"properties": {"fill": color(c)},
             "selector": {"data": [{"scopeId": {"Comparison": {
                 "ComparisonKind": 0,
                 "Left": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
                 "Right": {"Literal": {"Value": f"'{v}'"}}}}}]}}
            for v, c in mapping.items()]


def not_blank_filter(ref: str) -> dict:
    table, column = ref.split(".", 1)
    col = {"Column": {"Expression": {"SourceRef": {"Source": "f"}}, "Property": column}}
    return {"name": uuid.uuid4().hex[:20], "type": "Categorical", "howCreated": 1,
            "expression": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
            "filter": {"Version": 2, "From": [{"Name": "f", "Entity": table, "Type": 0}],
                       "Where": [{"Condition": {"Not": {"Expression": {"In": {
                           "Expressions": [col], "Values": [[{"Literal": {"Value": "null"}}]]}}}}}]}}


class Field:
    def __init__(self, name: str):
        """A measure name, or a column written "Table.Column"."""
        self.measure = name in MEASURE_TABLE
        if self.measure:
            self.table, self.name = MEASURE_TABLE[name], name
        else:
            self.table, self.name = name.split(".", 1)

    @property
    def ref(self) -> str:
        return f"{self.table}.{self.name}"

    def expr(self) -> dict:
        kind = "Measure" if self.measure else "Column"
        return {kind: {"Expression": {"SourceRef": {"Source": ALIAS[self.table]}}, "Property": self.name}}

    def select(self) -> dict:
        return {**self.expr(), "Name": self.ref}


class Page:
    def __init__(self, title: str, subtitle: str):
        self.title, self.subtitle = title, subtitle
        self.visuals: list[dict] = []
        self.z = 0

    def _add(self, x, y, w, h, single: dict, filters: list | None = None) -> None:
        self.z += 1000
        cfg = {"name": uuid.uuid4().hex[:20],
               "layouts": [{"id": 0, "position": {"x": x, "y": y, "z": self.z, "width": w, "height": h,
                                                  "tabOrder": self.z}}],
               "singleVisual": single}
        self.visuals.append({"x": x, "y": y, "z": self.z, "width": w, "height": h,
                             "config": json.dumps(cfg, ensure_ascii=False),
                             "filters": json.dumps(filters or [], ensure_ascii=False)})

    def visual(self, vtype, x, y, w, h, roles: dict[str, list[str]], title: str | None = None,
               objects: dict | None = None, order_by: tuple[str, str] | None = None, vc: dict | None = None,
               not_blank: list[str] | None = None) -> None:
        fields: dict[str, Field] = {}
        projections = {}
        for role, names in roles.items():
            projections[role] = []
            for n in names:
                f = fields.setdefault(n, Field(n))
                item = {"queryRef": f.ref}
                if role in ("Category", "Values") and not f.measure and vtype in ("lineChart", "slicer", "areaChart"):
                    item["active"] = True
                projections[role].append(item)
        tables = sorted({f.table for f in fields.values()})
        query = {"Version": 2, "From": [{"Name": ALIAS[t], "Entity": t, "Type": 0} for t in tables],
                 "Select": [f.select() for f in fields.values()]}
        if order_by is None and vtype in SORTED_BY_VALUE:
            first_measure = next((n for n, f in fields.items() if f.measure), None)
            if first_measure:
                order_by = (first_measure, "desc")
        if order_by:
            f = fields.get(order_by[0]) or Field(order_by[0])
            query["OrderBy"] = [{"Direction": 2 if order_by[1] == "desc" else 1, "Expression": f.expr()}]
        vc_objects = dict(vc or {})
        if title:
            vc_objects["title"] = obj(show=True, text=title)
        single = {"visualType": vtype, "projections": projections, "prototypeQuery": query,
                  "drillFilterOtherVisuals": True, "objects": objects or {}, "vcObjects": vc_objects}
        self._add(x, y, w, h, single, [not_blank_filter(c) for c in not_blank or []])

    # -- building blocks ---------------------------------------------------------------
    def header(self) -> None:
        paragraphs = [
            {"textRuns": [{"value": "ShopLog Insight  ", "textStyle": {"fontFamily": "Segoe UI Semibold",
                                                                       "fontSize": "20pt", "color": "#FFFFFF"}},
                          {"value": "│  " + self.title, "textStyle": {"fontFamily": "Segoe UI Light",
                                                                    "fontSize": "20pt", "color": "#93C5FD"}}]},
            {"textRuns": [{"value": self.subtitle, "textStyle": {"fontFamily": "Segoe UI", "fontSize": "10pt",
                                                                 "color": "#CBD5E1"}}]},
        ]
        single = {"visualType": "textbox", "drillFilterOtherVisuals": True,
                  "objects": {"general": [{"properties": {"paragraphs": paragraphs}}]},
                  "vcObjects": {"background": obj(show=True, color=f"@{NAVY}", transparency=0),
                                "border": obj(show=False), "dropShadow": obj(show=False),
                                "padding": obj(top=12, left=24, right=12, bottom=8)}}
        self._add(0, 0, 1280, 76, single)

    def slicers(self) -> None:
        self.visual("slicer", 650, 88, 610, 56, {"Values": ["Dim_Date.Date"]},
                    objects={"data": obj(mode="Between")})
        for i, field in enumerate(["Dim_Service.Service", "Dim_Niveau.Niveau", "Dim_TypeLog.Type de log"]):
            self.visual("slicer", 20 + i * 210, 88, 200, 56, {"Values": [field]},
                        objects={"data": obj(mode="Dropdown"), "selection": obj(selectAllCheckboxEnabled=True)})

    def cards(self, measures: list[str], y: int = 156) -> None:
        gap, x0 = 12, 20
        w = (1240 - gap * (len(measures) - 1)) / len(measures)
        for i, m in enumerate(measures):
            self.visual("card", round(x0 + i * (w + gap)), y, round(w), 96, {"Values": [m]},
                        objects={"labels": obj(labelDisplayUnits=1, color=f"@{NAVY}", fontSize=22),
                                 "categoryLabels": obj(show=True, fontSize=10)},
                        vc={"border": obj(show=True, color=f"@{BORDER}", radius=10)})


TABLE_STYLE = {"total": obj(totals=False), "values": obj(fontSize=10), "columnHeaders": obj(fontSize=10)}


def build_pages() -> list[Page]:
    pages = []
    row1, h1 = 264, 216
    row2, h2 = 492, 212

    p = Page("Vue d'ensemble", "Activité globale de la plateforme e-commerce : volumes, ventes, erreurs et fraude")
    p.header(); p.slicers()
    p.cards(["Nb logs", "Chiffre d'affaires", "Ventes", "Taux d'échec paiement", "Taux d'erreur", "Alertes fraude"])
    p.visual("areaChart", 20, row1, 800, h1, {"Category": ["Dim_Date.Date"], "Series": ["Dim_Niveau.Niveau"], "Y": ["Nb logs"]},
             title="Volume de logs par jour et par niveau",
             objects={"dataPoint": colors_by_value("Dim_Niveau.Niveau", LEVEL_COLORS)})
    p.visual("donutChart", 832, row1, 428, h1, {"Category": ["Dim_Niveau.Niveau"], "Y": ["Nb logs"]},
             title="Répartition par niveau",
             objects={"labels": obj(labelStyle="Category, percent of total"),
                      "dataPoint": colors_by_value("Dim_Niveau.Niveau", LEVEL_COLORS)})
    p.visual("clusteredBarChart", 20, row2, 616, h2, {"Category": ["Dim_Service.Service"], "Y": ["Nb logs"]},
             title="Logs par service", objects={"labels": obj(show=True)})
    p.visual("clusteredColumnChart", 648, row2, 612, h2, {"Category": ["Dim_Service.Service"], "Y": ["Erreurs"]},
             title="Erreurs (ERROR + CRITICAL) par service",
             objects={"labels": obj(show=True), "dataPoint": obj(fill="@#EF4444")})
    pages.append(p)

    p = Page("Ventes & paiements", "Chiffre d'affaires, panier moyen et qualité des paiements")
    p.header(); p.slicers()
    p.cards(["Chiffre d'affaires", "Ventes", "Panier moyen", "Paiements réussis", "Paiements échoués",
             "Taux d'échec paiement"])
    p.visual("lineClusteredColumnComboChart", 20, row1, 800, h1,
             {"Category": ["Dim_Date.Date"], "Y": ["Chiffre d'affaires"], "Y2": ["Ventes"]},
             title="Chiffre d'affaires et nombre de ventes par jour")
    p.visual("donutChart", 832, row1, 428, h1, {"Category": ["Dim_Paiement.Libellé paiement"], "Y": ["Chiffre d'affaires"]},
             title="CA par moyen de paiement", objects={"labels": obj(labelStyle="Category, percent of total")})
    p.visual("clusteredColumnChart", 20, row2, 616, h2,
             {"Category": ["Dim_Paiement.Libellé paiement"], "Y": ["Paiements réussis", "Paiements échoués"]},
             title="Paiements réussis vs échoués par moyen de paiement", objects={"labels": obj(show=True)})
    p.visual("clusteredBarChart", 648, row2, 612, h2, {"Category": ["Dim_Pays.Pays"], "Y": ["Chiffre d'affaires"]},
             title="Chiffre d'affaires par pays", objects={"labels": obj(show=True, labelDisplayUnits=1)},
             not_blank=["Dim_Pays.Pays"])
    pages.append(p)

    p = Page("Erreurs & performance", "Incidents applicatifs, codes HTTP, temps de réponse et lignes rejetées")
    p.header(); p.slicers()
    p.cards(["Erreurs", "Critiques", "Taux d'erreur", "Temps de réponse moyen", "Latence BDD moyenne",
             "Lignes rejetées"])
    p.visual("lineChart", 20, row1, 616, h1, {"Category": ["Dim_Date.Date"], "Y": ["Erreurs", "Critiques"]},
             title="Évolution des erreurs par jour")
    p.visual("clusteredBarChart", 648, row1, 612, h1, {"Category": ["Fait_Incidents.Code erreur"], "Y": ["Erreurs HTTP"]},
             title="Erreurs HTTP par code", objects={"labels": obj(show=True), "dataPoint": obj(fill="@#EF4444")})
    p.visual("clusteredColumnChart", 20, row2, 500, h2, {"Category": ["Dim_Endpoint.Endpoint"], "Y": ["Temps de réponse moyen"]},
             title="Temps de réponse moyen par endpoint (ms)", not_blank=["Dim_Endpoint.Endpoint"],
             objects={"labels": obj(show=True), "dataPoint": obj(fill="@#F59E0B")})
    p.visual("tableEx", 532, row2, 728, h2,
             {"Values": ["Fait_Logs.Horodatage", "Dim_Service.Service", "Dim_Niveau.Niveau", "Fait_Logs.Message", "Erreurs"]},
             title="Dernières erreurs", order_by=("Fait_Logs.Horodatage", "desc"), objects=TABLE_STYLE)
    pages.append(p)

    p = Page("Clients & fraude", "Parcours d'achat, conversion, géographie des clients et alertes de fraude")
    p.header(); p.slicers()
    p.cards(["Utilisateurs actifs", "Sessions", "Taux de conversion", "Taux d'abandon panier", "Alertes fraude",
             "Score de risque moyen"])
    p.visual("funnel", 20, row1, 400, h1, {"Category": ["Fait_Activite.Événement"], "Y": ["Événements"]},
             title="Parcours client (vue → panier → checkout)", objects={"labels": obj(show=True)})
    p.visual("clusteredBarChart", 432, row1, 400, h1, {"Category": ["Dim_Pays.Pays"], "Y": ["Utilisateurs géolocalisés"]},
             title="Utilisateurs par pays", objects={"labels": obj(show=True)})
    p.visual("clusteredBarChart", 844, row1, 416, h1, {"Category": ["Fait_Fraude.Motif fraude"], "Y": ["Alertes fraude"]},
             title="Alertes fraude par motif", objects={"labels": obj(show=True), "dataPoint": obj(fill="@#8B5CF6")})
    p.visual("tableEx", 20, row2, 1240, h2,
             {"Values": ["Fait_Fraude.Horodatage", "Fait_Fraude.IP client", "Dim_Pays.Pays", "Fait_Fraude.Ville",
                         "Fait_Fraude.Utilisateur", "Fait_Fraude.Motif fraude", "Score de risque max"]},
             title="Alertes de fraude (score le plus élevé en premier)", order_by=("Score de risque max", "desc"),
             objects=TABLE_STYLE)
    pages.append(p)
    return pages


def write_report(dest: Path) -> None:
    static = dest / "StaticResources"
    (static / "SharedResources" / "BaseThemes").mkdir(parents=True, exist_ok=True)
    (static / "RegisteredResources").mkdir(parents=True, exist_ok=True)
    base_src = PBI_BIN / "WebView2Resources/minerva/sharedresources/BaseThemes" / f"{BASE_THEME}.json"
    if base_src.exists():
        shutil.copy(base_src, static / "SharedResources" / "BaseThemes" / f"{BASE_THEME}.json")
    theme_file = "ShopLogTheme.json"
    (static / "RegisteredResources" / theme_file).write_text(json.dumps(THEME, indent=2, ensure_ascii=False),
                                                              encoding="utf-8")
    (dest / "definition.pbir").write_text(json.dumps(
        {"version": "1.0", "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}}}, indent=2),
        encoding="utf-8")

    sections = []
    for i, page in enumerate(build_pages()):
        sections.append({"name": f"ReportSection{i + 1}", "displayName": page.title, "displayOption": 1,
                         "ordinal": i, "width": 1280, "height": 720, "config": "{}", "filters": "[]",
                         "visualContainers": page.visuals})
    config = {"version": "5.43",
              "themeCollection": {"baseTheme": {"name": BASE_THEME, "version": "5.69", "type": 2},
                                  "customTheme": {"name": theme_file, "version": "5.69", "type": 1}},
              "activeSectionIndex": 0,
              "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": 1}}
    report = {
        "config": json.dumps(config),
        "layoutOptimization": 0,
        "resourcePackages": [
            {"resourcePackage": {"name": "SharedResources", "type": 2, "disabled": False,
                                 "items": [{"type": 202, "path": f"BaseThemes/{BASE_THEME}.json",
                                            "name": BASE_THEME}]}},
            {"resourcePackage": {"name": "RegisteredResources", "type": 1, "disabled": False,
                                 "items": [{"type": 201, "path": theme_file, "name": theme_file}]}},
        ],
        "sections": sections,
    }
    (dest / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")


def windows_path(path: Path) -> str:
    if shutil.which("wslpath"):
        return subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, check=True).stdout.strip()
    return str(path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", default=str(ROOT / "powerbi"), help="dossier du projet Power BI")
    parser.add_argument("--data", default=str(ROOT / "data" / "powerbi"), help="dossier des CSV exportés")
    args = parser.parse_args(argv)

    out = Path(args.out)
    for sub in (f"{NAME}.Report", f"{NAME}.SemanticModel"):
        shutil.rmtree(out / sub, ignore_errors=True)
    out.mkdir(parents=True, exist_ok=True)
    data_dir = windows_path(Path(args.data).resolve())
    write_model(out / f"{NAME}.SemanticModel", data_dir)
    write_report(out / f"{NAME}.Report")
    (out / f"{NAME}.pbip").write_text(json.dumps(
        {"version": "1.0", "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
         "settings": {"enableAutoRecovery": True}}, indent=2), encoding="utf-8")
    (out / ".gitignore").write_text("**/.pbi/localSettings.json\n**/.pbi/cache.abf\n", encoding="utf-8")
    print(f"Projet Power BI : {out / (NAME + '.pbip')}")
    print(f"  (Windows : {windows_path(out / (NAME + '.pbip'))})")
    print(f"  Données lues dans : {data_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
