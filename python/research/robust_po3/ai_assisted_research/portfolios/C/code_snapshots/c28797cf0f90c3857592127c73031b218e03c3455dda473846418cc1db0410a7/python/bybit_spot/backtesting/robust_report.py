"""Write a self-contained research readout from persisted experiment evidence."""

from __future__ import annotations

import json
from pathlib import Path

from ..io import atomic_write_json
from .robust_validation import passes_research_targets, training_rank


def write_report(folder: Path):
    summaries = json.loads((folder/"summaries.json").read_text())
    selections = json.loads((folder/"selections.json").read_text()) if (folder/"selections.json").exists() else []
    validation = json.loads((folder/"validation.json").read_text()) if (folder/"validation.json").exists() else []
    candidates = []
    specifications = {json.dumps(row["specification"], sort_keys=True) for row in selections}
    for encoded in sorted(specifications):
        chosen = [row for row in selections if json.dumps(row["specification"], sort_keys=True) == encoded]
        results = [row["test"] for row in chosen]
        candidates.append({
            "specification": json.loads(encoded), "folds": len(results),
            "profitable_test_folds": sum(row["net_return"] > 0 for row in results),
            "worst_test_drawdown": max(row["max_equity_drawdown"] for row in results),
            "median_test_return": sorted(row["net_return"] for row in results)[len(results)//2],
            "total_test_trades": sum(row["trades"] for row in results),
            "validation_gates_passed": sum(row["validation_gate_pass"] for row in chosen),
            "test_target_passes": sum(passes_research_targets(row) for row in results),
            "liquidations": sum(row["liquidations"] for row in results),
            "parameters_by_fold": [row["parameters"] for row in chosen],
            "production_eligible": False,
        })
    candidates.sort(key=lambda row: (row["validation_gates_passed"], row["profitable_test_folds"],
                                     row["test_target_passes"], -row["worst_test_drawdown"]), reverse=True)
    atomic_write_json(folder/"stable_alternatives.json", candidates)
    lines = [
        "# نتائج بحث استدامة العقود الدائمة", "",
        "النتائج مؤقتة وبتستخدم الجداول الحالية لهامش الصيانة حسب موافقة المستخدم. تاريخ تغييرات أحجام العقود والشرائح خلال ٢٠٢٦ لسه غير متحقق. نموذج التصفية محافظ داخل حدود الدقيقة، وإغلاق المحفظة بالكامل مختلف عن تخفيض الشرائح الجزئي في البورصة.",
        "",
        "رأس المال ١٠٠ ألف تيثر لكل تجربة بمحفظة واحدة. مخاطرة كل صفقة بتتحسب من القيمة الحالية، والتكلفة المتوقعة للدخول والخروج عند الوقف بتدخل في التحجيم. التمويل بمعدلاته التاريخية، والربح العائم محسوب بالسعر المرجعي.",
        "",
        "٢٠٢٦ سبق الاطلاع عليها، ومجموعتا المرشحين اتختاروا بعد الاطلاع على نتائج سابقة. فترات الاختبار هنا بحثية خارج نافذة التدريب، ولم يتم وصفها كفترة نهائية لم تُمس.",
        "",
        "| المجموعة والفريم والاتجاه | العائد بعد التكاليف | أقصى تراجع | معامل الربح | الصفقات |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in summaries:
        if row["phase"] != "baseline":
            continue
        spec = row["specification"]
        label = f"{spec['universe']} / {spec['period']} / {spec['direction']}"
        pf = "-" if row["profit_factor"] is None else f"{row['profit_factor']:.3f}"
        lines.append(f"| {label} | {100*row['net_return']:.2f}% | {100*row['max_equity_drawdown']:.2f}% | {pf} | {row['trades']} |")
    lines += ["", "## البدائل الأكثر استقرارًا في الطيات البحثية", "",
              "الترتيب بيقدّم اجتياز بوابات التحقق وعدد الطيات المربحة وحدود التراجع. القيم دي تشخيص بحثي، ومفيش إعداد تم اختياره للإنتاج.", ""]
    for item in candidates[:5]:
        lines.append(f"- {json.dumps(item['specification'])} — طيات مربحة {item['profitable_test_folds']}/{item['folds']}، "
                     f"أسوأ تراجع {100*item['worst_test_drawdown']:.2f}%، وصفقات الاختبار {item['total_test_trades']}.")
    if not candidates:
        lines.append("التحسين المتدرج لسه ما أنتجش اختيارات طيات مكتملة.")
    lines += ["", "## تفاصيل قابلة للمراجعة", "",
              "كل تجربة ليها سجل معلمات وتقسيم زمني وبصمات بيانات وكود محفوظ، وسجل صفقات ورفض فرص مضغوطين، وقيمة المحفظة كل دقيقة، وأداء يومي وشهري. إعادة استخدام النتائج مرتبطة ببصمات المعلمات ومصادر البيانات والكود.",
              "",
              "حدود باريتو متاحة لكل مرحلة وطية بشكل مستقل. إعادة سحب كتل العوائد وضغوط التكاليف والارتباط ومقارنات الجيران محفوظة في ملف التحقق. العينة الدنيا البحثية الافتراضية ٣٠ صفقة.",
              "",
              "اختبارات التكاليف بتفترض تنفيذ أوامر آخذة للسيولة في الدخول والخروج. دفتر أوامر تاريخي أو أسعار تنفيذ فعلية للحساب مش متاحة في البيانات الحالية.",
              "",
              "الفترة المستقبلية المحجوزة تبدأ ١٢ ديسمبر ٢٠٢٦ لمدة ٩٠ يوم على الأقل، وأي تحسين عليها ممنوع ضمن الخطة الحالية."]
    (folder/"REPORT.md").write_text("\n".join(lines)+"\n", encoding="utf-8")
    return {"stable_alternatives": len(candidates), "baselines": sum(r["phase"] == "baseline" for r in summaries),
            "validation_records": len(validation), "production_selection": None}
