import React, { useEffect, useState } from 'react';
import {
  FileText,
  Upload,
  CheckCircle2,
  AlertCircle,
  Download,
  RefreshCw,
  Settings,
  FolderPlus,
  Sliders,
  Play,
  Eye,
  X,
  RotateCcw,
  Layers,
  Search,
} from 'lucide-react';
import { api } from '../api';

type SubTab = 'templates' | 'generate' | 'history' | 'categories' | 'settings';

export const DocumentManagementSection: React.FC = () => {
  const [subTab, setSubTab] = useState<SubTab>('templates');
  const [categories, setCategories] = useState<any[]>([]);
  const [templates, setTemplates] = useState<any[]>([]);
  const [employees, setEmployees] = useState<any[]>([]);
  const [docs, setDocs] = useState<any[]>([]);
  const [catalog, setCatalog] = useState<any | null>(null);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Template Manager state
  const [tplName, setTplName] = useState('');
  const [tplCatId, setTplCatId] = useState<string>('');
  const [tplDesc, setTplDesc] = useState('');
  const [parentTplId, setParentTplId] = useState<string>('');
  const [tplFile, setTplFile] = useState<File | null>(null);
  const [uploadingTpl, setUploadingTpl] = useState(false);

  // Field Mapping & Testing Drawer state
  const [configTpl, setConfigTpl] = useState<any | null>(null);
  const [configFields, setConfigFields] = useState<any[]>([]);
  const [savingFields, setSavingFields] = useState(false);
  const [testingTpl, setTestingTpl] = useState(false);
  const [testSampleVals, setTestSampleVals] = useState<Record<string, string>>({});
  const [testResult, setTestResult] = useState<any | null>(null);

  // Generate Documents state
  const [genEmpId, setGenEmpId] = useState('');
  const [genCatId, setGenCatId] = useState('');
  const [genTplId, setGenTplId] = useState('');
  const [genFields, setGenFields] = useState<any[]>([]);
  const [genValues, setGenValues] = useState<Record<string, string>>({});
  const [genRemarks, setGenRemarks] = useState('');
  const [genPreview, setGenPreview] = useState<any | null>(null);
  const [generating, setGenerating] = useState(false);
  const [activeJob, setActiveJob] = useState<any | null>(null);

  // Generated Documents Filters & Detail Modal
  const [histSearch, setHistSearch] = useState('');
  const [histCat, setHistCat] = useState('ALL');
  const [histStatus, setHistStatus] = useState('ALL');
  const [detailDoc, setDetailDoc] = useState<any | null>(null);

  // Categories state
  const [newCatName, setNewCatName] = useState('');
  const [newCatDesc, setNewCatDesc] = useState('');

  // Company Settings state
  const [compSettings, setCompSettings] = useState({
    company_name: 'Expandit',
    company_address: '',
    company_email: '',
    company_phone: '',
    company_website: '',
    default_signatory_name: 'HR Director',
    default_signatory_designation: 'Authorized Signatory',
    document_number_prefix: 'EXP',
  });
  const [savingSettings, setSavingSettings] = useState(false);

  const loadAll = async () => {
    try {
      setLoading(true);
      const [cats, tpls, emps, docList, catlg, sett] = await Promise.all([
        api.getDocumentCategories(true).catch(() => []),
        api.getDocTemplates().catch(() => []),
        api.getEmployees().catch(() => []),
        api.getDocumentsHistory().catch(() => []),
        api.getDocumentFieldCatalog().catch(() => null),
        api.getDocumentSettings().catch(() => null),
      ]);
      setCategories(cats);
      setTemplates(tpls);
      setEmployees(emps);
      setDocs(docList);
      setCatalog(catlg);
      if (cats.length > 0 && !tplCatId) setTplCatId(String(cats[0].id));
      if (sett) {
        setCompSettings({
          company_name: sett.company_name || 'Expandit',
          company_address: sett.company_address || '',
          company_email: sett.company_email || '',
          company_phone: sett.company_phone || '',
          company_website: sett.company_website || '',
          default_signatory_name: sett.default_signatory_name || 'HR Director',
          default_signatory_designation: sett.default_signatory_designation || 'Authorized Signatory',
          document_number_prefix: sett.document_number_prefix || 'EXP',
        });
      }
    } catch (err: any) {
      setError(err.message || 'Failed to load Document Management data');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadAll();
  }, []);

  // Prefill employee & company values when employee + active template selected
  useEffect(() => {
    if (!genEmpId || !genTplId) {
      setGenFields([]);
      setGenValues({});
      setGenPreview(null);
      return;
    }
    let cancelled = false;
    api
      .prefillDocumentGeneration(Number(genTplId), genEmpId)
      .then((res) => {
        if (cancelled) return;
        setGenFields(res.fields || []);
        const init: Record<string, string> = {};
        for (const f of res.fields || []) {
          init[f.placeholder_name] = f.resolved_value || '';
        }
        setGenValues(init);
        setGenPreview(null);
      })
      .catch((err: any) => {
        if (!cancelled) setError(err.message || 'Failed to prefill employee fields');
      });
    return () => {
      cancelled = true;
    };
  }, [genEmpId, genTplId]);

  const handleUploadTemplate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!tplFile || !tplName.trim() || !tplCatId) return;
    try {
      setUploadingTpl(true);
      setError(null);
      setNotice(null);
      const fd = new FormData();
      fd.append('name', tplName.trim());
      fd.append('category_id', tplCatId);
      fd.append('description', tplDesc.trim());
      if (parentTplId) fd.append('parent_template_id', parentTplId);
      fd.append('file', tplFile);
      const res = await api.uploadDocTemplate(fd);
      setTplName('');
      setTplDesc('');
      setParentTplId('');
      setTplFile(null);
      setNotice(
        res.warning ||
          `Uploaded "${res.template.name}" v${res.template.version} (${res.fields.length} placeholders detected). Configure & test mappings before activating.`
      );
      setConfigTpl(res.template);
      setConfigFields(res.fields || []);
      setTestResult(null);
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Template upload failed');
    } finally {
      setUploadingTpl(false);
    }
  };

  const openFieldConfig = async (tpl: any) => {
    try {
      setError(null);
      const flds = await api.getDocTemplateFields(tpl.id);
      setConfigTpl(tpl);
      setConfigFields(flds);
      setTestSampleVals({});
      setTestResult(null);
    } catch (err: any) {
      setError(err.message || 'Failed to load template fields');
    }
  };

  const handleSaveFieldMappings = async () => {
    if (!configTpl) return;
    try {
      setSavingFields(true);
      setError(null);
      const updated = await api.updateDocTemplateFields(configTpl.id, configFields);
      setConfigFields(updated);
      setNotice(`Saved field mappings for "${configTpl.name}" v${configTpl.version}.`);
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to save field mappings');
    } finally {
      setSavingFields(false);
    }
  };

  const handleRunTemplateTest = async () => {
    if (!configTpl) return;
    try {
      setTestingTpl(true);
      setError(null);
      const res = await api.testDocTemplate(configTpl.id, testSampleVals);
      setTestResult(res);
      setNotice(`Test PDF generated successfully (${res.pages} page(s) via ${res.converter}).`);
    } catch (err: any) {
      setError(err.message || 'Template test PDF generation failed');
    } finally {
      setTestingTpl(false);
    }
  };

  const downloadBase64File = (b64: string, mime: string, filename: string) => {
    const bin = atob(b64);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    const url = URL.createObjectURL(new Blob([arr], { type: mime }));
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const handleToggleTemplateActive = async (tpl: any, nextActive: boolean) => {
    try {
      setError(null);
      setNotice(null);
      await api.updateDocTemplate(tpl.id, { is_active: nextActive });
      setNotice(`Template "${tpl.name}" v${tpl.version} ${nextActive ? 'activated' : 'deactivated'}.`);
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to update template status');
    }
  };

  const handlePreviewGeneration = async () => {
    try {
      setError(null);
      const res = await api.previewDocumentGeneration({
        employee_id: genEmpId,
        template_id: Number(genTplId),
        field_values: genValues,
      });
      setGenPreview(res);
    } catch (err: any) {
      setError(err.message || 'Preview validation failed');
    }
  };

  const handleGeneratePdf = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      setGenerating(true);
      setError(null);
      setNotice(null);
      const idempKey = `gen_${genEmpId}_${genTplId}_${Date.now()}`;
      const res = await api.generateDocumentPdf({
        employee_id: genEmpId,
        template_id: Number(genTplId),
        field_values: genValues,
        remarks: genRemarks || undefined,
        idempotency_key: idempKey,
      });
      setActiveJob(res);

      // Poll job status until COMPLETED or FAILED
      let current = res;
      for (let i = 0; i < 30; i++) {
        if (current.job_status === 'COMPLETED' || current.job_status === 'FAILED') break;
        await new Promise((r) => setTimeout(r, 1000));
        current = await api.getDocumentJobStatus(res.id);
        setActiveJob(current);
      }

      if (current.job_status === 'COMPLETED') {
        setNotice(`PDF generated and saved to employee history (${current.document_number}).`);
        await loadAll();
      } else if (current.job_status === 'FAILED') {
        setError(current.job_error || 'PDF conversion failed.');
      }
    } catch (err: any) {
      setError(err.message || 'Document generation failed');
    } finally {
      setGenerating(false);
    }
  };

  const handleCreateCategory = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newCatName.trim()) return;
    try {
      setError(null);
      await api.createDocumentCategory({ name: newCatName.trim(), description: newCatDesc.trim() || undefined });
      setNewCatName('');
      setNewCatDesc('');
      setNotice('Document category created.');
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to create category');
    }
  };

  const handleSaveSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      setSavingSettings(true);
      setError(null);
      await api.updateDocumentSettings(compSettings);
      setNotice('Document company settings saved.');
      await loadAll();
    } catch (err: any) {
      setError(err.message || 'Failed to save settings');
    } finally {
      setSavingSettings(false);
    }
  };

  const activeTemplatesForCategory = templates.filter(
    (t) => t.is_active && (!genCatId || String(t.category_id) === genCatId)
  );

  const filteredHistory = docs.filter((d) => {
    if (histCat !== 'ALL' && d.document_type !== histCat) return false;
    if (histStatus !== 'ALL' && d.status !== histStatus && d.job_status !== histStatus) return false;
    if (histSearch.trim()) {
      const q = histSearch.trim().toLowerCase();
      return (
        (d.employee_name || '').toLowerCase().includes(q) ||
        (d.employee_id || '').toLowerCase().includes(q) ||
        (d.document_number || '').toLowerCase().includes(q)
      );
    }
    return true;
  });

  return (
    <div className="space-y-6">
      {/* Header & 5 Subsections Nav */}
      <div className="glass-panel rounded-2xl p-4 flex flex-col lg:flex-row lg:items-center justify-between gap-3 border border-white/80">
        <div>
          <h2 className="text-lg font-bold text-[#16194F] flex items-center gap-2">
            <FileText className="w-5 h-5 text-[#00A3E0]" />
            <span>Document Management &amp; PDF Automation</span>
          </h2>
          <p className="text-xs text-slate-500">
            Upload Word (.docx) templates, map placeholders to live HRMS employee data, test &amp; convert to formatted PDFs.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1 bg-white/75 p-1 rounded-xl border border-slate-200 text-xs font-bold">
          {([
            { id: 'templates', label: 'Template Manager' },
            { id: 'generate', label: 'Generate Documents' },
            { id: 'history', label: `Generated Documents (${docs.length})` },
            { id: 'categories', label: 'Categories' },
            { id: 'settings', label: 'Settings' },
          ] as const).map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setSubTab(t.id)}
              className={`cursor-pointer px-3 py-1.5 rounded-lg transition-colors ${
                subTab === t.id ? 'bg-[#16194F] text-white' : 'text-slate-600 hover:bg-slate-100'
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>
      </div>

      {notice && (
        <div className="p-3 rounded-xl bg-emerald-50 text-emerald-800 text-xs border border-emerald-200 flex items-center gap-2">
          <CheckCircle2 className="w-4 h-4 shrink-0 text-emerald-600" />
          <span>{notice}</span>
        </div>
      )}
      {error && (
        <div className="p-3 rounded-xl bg-red-50 text-red-700 text-xs border border-red-200 flex items-center gap-2">
          <AlertCircle className="w-4 h-4 shrink-0 text-red-600" />
          <span>{error}</span>
        </div>
      )}

      {loading ? (
        <div className="py-12 text-center text-xs text-slate-400">Loading Document Management...</div>
      ) : subTab === 'templates' ? (
        <div className="space-y-6">
          <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
            {/* Upload New Template / New Version */}
            <div className="glass-panel rounded-2xl p-5 border border-white/80">
              <h3 className="text-sm font-bold text-[#16194F] mb-3 flex items-center gap-1.5">
                <Upload className="w-4 h-4 text-[#00A3E0]" />
                <span>Upload Word (.docx) Template</span>
              </h3>
              <form onSubmit={handleUploadTemplate} className="space-y-3">
                <input
                  type="text"
                  required
                  value={tplName}
                  onChange={(e) => setTplName(e.target.value)}
                  placeholder="Template Name (e.g., Internship Completion Certificate)"
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
                <select
                  required
                  value={tplCatId}
                  onChange={(e) => setTplCatId(e.target.value)}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs font-semibold text-[#16194F]"
                >
                  <option value="">Select Document Category...</option>
                  {categories.filter((c) => c.is_active).map((c) => (
                    <option key={c.id} value={c.id}>{c.name}</option>
                  ))}
                </select>
                <select
                  value={parentTplId}
                  onChange={(e) => {
                    setParentTplId(e.target.value);
                    const p = templates.find((t) => String(t.id) === e.target.value);
                    if (p) {
                      setTplName(p.name);
                      if (p.category_id) setTplCatId(String(p.category_id));
                    }
                  }}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                >
                  <option value="">New Template (v1)</option>
                  {templates.map((t) => (
                    <option key={t.id} value={t.id}>New Version of: {t.name} (v{t.version})</option>
                  ))}
                </select>
                <textarea
                  rows={2}
                  value={tplDesc}
                  onChange={(e) => setTplDesc(e.target.value)}
                  placeholder="Description (optional)"
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
                <input
                  type="file"
                  required
                  accept=".docx"
                  onChange={(e) => setTplFile(e.target.files?.[0] || null)}
                  className="text-xs"
                />
                <p className="text-[10px] text-slate-500">
                  Use <code>{'{{employee_name}}'}</code>, <code>{'{{designation}}'}</code>, <code>{'{{department}}'}</code>, <code>{'{{joining_date}}'}</code>, <code>{'{{end_date}}'}</code>, <code>{'{{project_name}}'}</code>, <code>{'{{company_name}}'}</code>, etc.
                </p>
                <button
                  type="submit"
                  disabled={uploadingTpl}
                  className="cursor-pointer w-full py-2 rounded-xl text-xs font-bold bg-[#16194F] hover:bg-[#1E2568] disabled:opacity-40 text-white"
                >
                  {uploadingTpl ? 'Uploading & Detecting Placeholders...' : 'Upload Word Template'}
                </button>
              </form>
            </div>

            {/* Templates List */}
            <div className="lg:col-span-2 glass-panel rounded-2xl p-5 border border-white/80">
              <div className="flex items-center justify-between mb-3">
                <h3 className="text-sm font-bold text-[#16194F] flex items-center gap-1.5">
                  <Layers className="w-4 h-4 text-[#00A3E0]" />
                  <span>Uploaded Word Templates ({templates.length})</span>
                </h3>
                <button type="button" onClick={loadAll} className="cursor-pointer p-1.5 rounded-lg hover:bg-slate-100 text-slate-500">
                  <RefreshCw className="w-4 h-4" />
                </button>
              </div>
              {templates.length === 0 ? (
                <p className="text-xs text-slate-400 italic py-8 text-center">No Word templates uploaded yet.</p>
              ) : (
                <div className="space-y-2.5 max-h-[440px] overflow-y-auto">
                  {templates.map((t) => (
                    <div key={t.id} className="p-3.5 rounded-xl bg-white/80 border border-slate-200 flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-xs">
                      <div>
                        <div className="font-bold text-[#16194F] flex items-center gap-2">
                          <span>{t.name}</span>
                          <span className="px-1.5 py-0.5 rounded bg-slate-100 text-slate-600 font-mono text-[10px]">v{t.version}</span>
                          <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${t.is_active ? 'bg-emerald-100 text-emerald-800' : 'bg-amber-100 text-amber-800'}`}>
                            {t.is_active ? 'ACTIVE' : 'INACTIVE'}
                          </span>
                        </div>
                        <div className="text-[11px] text-slate-500 mt-0.5">
                          {t.category_name} · {t.original_filename} · {t.field_count} placeholder(s) · By {t.created_by}
                        </div>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                        <button
                          type="button"
                          onClick={() => openFieldConfig(t)}
                          className="cursor-pointer px-2.5 py-1 rounded-lg bg-indigo-50 hover:bg-indigo-100 text-indigo-800 border border-indigo-200 text-[11px] font-bold flex items-center gap-1"
                        >
                          <Sliders className="w-3 h-3" /> Map &amp; Test
                        </button>
                        <button
                          type="button"
                          onClick={() => handleToggleTemplateActive(t, !t.is_active)}
                          className={`cursor-pointer px-2.5 py-1 rounded-lg text-[11px] font-bold ${
                            t.is_active
                              ? 'bg-slate-100 hover:bg-slate-200 text-slate-700'
                              : 'bg-emerald-600 hover:bg-emerald-700 text-white'
                          }`}
                        >
                          {t.is_active ? 'Deactivate' : 'Activate'}
                        </button>
                        <button
                          type="button"
                          onClick={async () => {
                            if (!window.confirm(`Remove template "${t.name}" (v${t.version})?`)) return;
                            try {
                              setError(null);
                              const res = await api.deleteDocumentTemplate(t.id);
                              setNotice(res.message || 'Template removed.');
                              if (configTpl?.id === t.id) setConfigTpl(null);
                              await loadAll();
                            } catch (err: any) {
                              setError(err.message || 'Failed to remove template');
                            }
                          }}
                          className="cursor-pointer px-2.5 py-1 rounded-lg bg-red-50 hover:bg-red-100 border border-red-200 text-[11px] font-bold text-red-700"
                        >
                          Remove
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Field Mapping Configuration & Template Testing Panel */}
          {configTpl && (
            <div className="glass-panel rounded-2xl p-5 border-2 border-indigo-200 space-y-4">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="text-sm font-bold text-[#16194F]">
                    Configure Field Mappings &amp; Test PDF — {configTpl.name} (v{configTpl.version})
                  </h3>
                  <p className="text-[11px] text-slate-500">
                    Map each detected Word placeholder to an Employee Database field, Company Setting, or Manual Input.
                  </p>
                </div>
                <button type="button" onClick={() => setConfigTpl(null)} className="cursor-pointer p-1.5 rounded-lg hover:bg-slate-100 text-slate-500">
                  <X className="w-4 h-4" />
                </button>
              </div>

              {configFields.length === 0 ? (
                <p className="text-xs text-slate-500 italic">No placeholders detected in this template.</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead>
                      <tr className="border-b border-slate-200 text-slate-500">
                        <th className="py-2 pr-2">Placeholder</th>
                        <th className="py-2 pr-2">Field Label</th>
                        <th className="py-2 pr-2">Field Type</th>
                        <th className="py-2 pr-2">Data Source</th>
                        <th className="py-2 pr-2">DB / Company Mapping</th>
                        <th className="py-2 pr-2">Default</th>
                        <th className="py-2 pr-2 text-center">Req</th>
                        <th className="py-2 text-center">Edit</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-100">
                      {configFields.map((f, idx) => (
                        <tr key={f.placeholder_name}>
                          <td className="py-2 pr-2 font-mono font-bold text-indigo-700">{`{{${f.placeholder_name}}}`}</td>
                          <td className="py-2 pr-2">
                            <input
                              type="text"
                              value={f.field_label}
                              onChange={(e) => {
                                const next = [...configFields];
                                next[idx] = { ...f, field_label: e.target.value };
                                setConfigFields(next);
                              }}
                              className="glass-input px-2 py-1 rounded-lg text-xs w-36"
                            />
                          </td>
                          <td className="py-2 pr-2">
                            <select
                              value={f.field_type}
                              onChange={(e) => {
                                const next = [...configFields];
                                next[idx] = { ...f, field_type: e.target.value };
                                setConfigFields(next);
                              }}
                              className="glass-input px-2 py-1 rounded-lg text-xs"
                            >
                              {(catalog?.field_types || ['TEXT', 'NUMBER', 'DATE', 'EMAIL', 'PHONE', 'TEXTAREA', 'DROPDOWN', 'EMPLOYEE_DB', 'COMPANY_SETTING']).map((ft: string) => (
                                <option key={ft} value={ft}>{ft}</option>
                              ))}
                            </select>
                          </td>
                          <td className="py-2 pr-2">
                            <select
                              value={f.data_source}
                              onChange={(e) => {
                                const src = e.target.value;
                                const next = [...configFields];
                                next[idx] = {
                                  ...f,
                                  data_source: src,
                                  database_field_mapping: src === 'MANUAL' ? null : f.database_field_mapping,
                                  editable: src === 'MANUAL' ? true : f.editable,
                                };
                                setConfigFields(next);
                              }}
                              className="glass-input px-2 py-1 rounded-lg text-xs"
                            >
                              <option value="EMPLOYEE_DB">Employee Database</option>
                              <option value="COMPANY_SETTINGS">Company Settings</option>
                              <option value="MANUAL">Manual Input</option>
                            </select>
                          </td>
                          <td className="py-2 pr-2">
                            {f.data_source === 'EMPLOYEE_DB' ? (
                              <select
                                value={f.database_field_mapping || ''}
                                onChange={(e) => {
                                  const next = [...configFields];
                                  next[idx] = { ...f, database_field_mapping: e.target.value };
                                  setConfigFields(next);
                                }}
                                className="glass-input px-2 py-1 rounded-lg text-xs w-44"
                              >
                                <option value="">Select Employee Field...</option>
                                {(catalog?.employee_db_fields || []).map((ef: any) => (
                                  <option key={ef.key} value={ef.key}>{ef.label}</option>
                                ))}
                              </select>
                            ) : f.data_source === 'COMPANY_SETTINGS' ? (
                              <select
                                value={f.database_field_mapping || ''}
                                onChange={(e) => {
                                  const next = [...configFields];
                                  next[idx] = { ...f, database_field_mapping: e.target.value };
                                  setConfigFields(next);
                                }}
                                className="glass-input px-2 py-1 rounded-lg text-xs w-44"
                              >
                                <option value="">Select Company Setting...</option>
                                {(catalog?.company_setting_fields || []).map((cf: any) => (
                                  <option key={cf.key} value={cf.key}>{cf.label}</option>
                                ))}
                              </select>
                            ) : (
                              <span className="text-[11px] text-slate-400 italic">HR enters at generation</span>
                            )}
                          </td>
                          <td className="py-2 pr-2">
                            <input
                              type="text"
                              value={f.default_value || ''}
                              onChange={(e) => {
                                const next = [...configFields];
                                next[idx] = { ...f, default_value: e.target.value };
                                setConfigFields(next);
                              }}
                              placeholder="Optional"
                              className="glass-input px-2 py-1 rounded-lg text-xs w-28"
                            />
                          </td>
                          <td className="py-2 pr-2 text-center">
                            <input
                              type="checkbox"
                              checked={Boolean(f.required)}
                              onChange={(e) => {
                                const next = [...configFields];
                                next[idx] = { ...f, required: e.target.checked };
                                setConfigFields(next);
                              }}
                            />
                          </td>
                          <td className="py-2 text-center">
                            <input
                              type="checkbox"
                              checked={Boolean(f.editable)}
                              onChange={(e) => {
                                const next = [...configFields];
                                next[idx] = { ...f, editable: e.target.checked };
                                setConfigFields(next);
                              }}
                            />
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-200">
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={savingFields}
                    onClick={handleSaveFieldMappings}
                    className="cursor-pointer px-4 py-1.5 rounded-xl bg-[#16194F] hover:bg-[#1E2568] disabled:opacity-40 text-white text-xs font-bold"
                  >
                    {savingFields ? 'Saving...' : 'Save Field Mappings'}
                  </button>
                  <button
                    type="button"
                    disabled={testingTpl}
                    onClick={handleRunTemplateTest}
                    className="cursor-pointer px-4 py-1.5 rounded-xl bg-[#00A3E0] hover:bg-[#0284C7] disabled:opacity-40 text-white text-xs font-bold flex items-center gap-1.5"
                  >
                    <Play className="w-3.5 h-3.5" />
                    <span>{testingTpl ? 'Converting Test PDF...' : 'Generate Test DOCX & PDF'}</span>
                  </button>
                </div>
                {!configTpl.is_active && (
                  <button
                    type="button"
                    onClick={() => handleToggleTemplateActive(configTpl, true)}
                    className="cursor-pointer px-4 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold"
                  >
                    Activate Template
                  </button>
                )}
              </div>

              {testResult && (
                <div className="p-4 rounded-xl bg-emerald-50/70 border border-emerald-200 space-y-2 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-bold text-emerald-900">
                      Test Passed: {testResult.pages} page(s) rendered via {testResult.converter}
                    </span>
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => downloadBase64File(testResult.pdf_base64, 'application/pdf', `TEST_${configTpl.name}.pdf`)}
                        className="cursor-pointer px-3 py-1 rounded-lg bg-emerald-600 text-white font-bold flex items-center gap-1"
                      >
                        <Download className="w-3 h-3" /> Download Test PDF
                      </button>
                      <button
                        type="button"
                        onClick={() =>
                          downloadBase64File(
                            testResult.docx_base64,
                            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                            `TEST_${configTpl.name}.docx`
                          )
                        }
                        className="cursor-pointer px-3 py-1 rounded-lg bg-white border border-slate-300 text-slate-700 font-bold flex items-center gap-1"
                      >
                        <Download className="w-3 h-3" /> Download Test DOCX
                      </button>
                    </div>
                  </div>
                  <div className="p-3 rounded-lg bg-white border border-emerald-100 max-h-40 overflow-y-auto whitespace-pre-wrap text-[11px] font-serif text-slate-700">
                    {(testResult.preview_lines || []).join('\n')}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      ) : subTab === 'generate' ? (
        <div className="glass-panel rounded-2xl p-5 border border-white/80 space-y-5">
          <h3 className="text-sm font-bold text-[#16194F]">Generate Formatted PDF Document</h3>
          <form onSubmit={handleGeneratePdf} className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Step 1: Select Employee *</label>
                <select
                  required
                  value={genEmpId}
                  onChange={(e) => setGenEmpId(e.target.value)}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                >
                  <option value="">Choose Employee...</option>
                  {employees.map((e) => (
                    <option key={e.employee_id} value={e.employee_id}>
                      {e.employee_id} — {e.name} ({e.department})
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Step 2: Document Category</label>
                <select
                  value={genCatId}
                  onChange={(e) => {
                    setGenCatId(e.target.value);
                    setGenTplId('');
                  }}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                >
                  <option value="">All Categories</option>
                  {categories.filter((c) => c.is_active).map((c) => (
                    <option key={c.id} value={c.id}>{c.name}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Step 3: Active Word Template *</label>
                <select
                  required
                  value={genTplId}
                  onChange={(e) => setGenTplId(e.target.value)}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs font-semibold text-[#16194F]"
                >
                  <option value="">Select Active Template...</option>
                  {activeTemplatesForCategory.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name} (v{t.version})
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {genFields.length > 0 && (
              <div className="space-y-4 pt-3 border-t border-slate-200/70">
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                  {genFields.map((f) => {
                    const isReadOnly = f.data_source !== 'MANUAL' && !f.editable;
                    return (
                      <div key={f.placeholder_name}>
                        <label className="text-[11px] font-bold text-slate-700 flex items-center justify-between mb-1">
                          <span>
                            {f.field_label} {f.required && <span className="text-red-500">*</span>}
                          </span>
                          <span className={`text-[9px] px-1.5 py-0.5 rounded font-semibold ${
                            f.data_source === 'MANUAL'
                              ? 'bg-amber-100 text-amber-800'
                              : 'bg-emerald-100 text-emerald-800'
                          }`}>
                            {f.data_source === 'MANUAL' ? 'Manual' : isReadOnly ? 'Auto (Read-Only)' : 'Auto (Editable)'}
                          </span>
                        </label>
                        {f.field_type === 'TEXTAREA' ? (
                          <textarea
                            rows={2}
                            required={f.required}
                            readOnly={isReadOnly}
                            value={genValues[f.placeholder_name] || ''}
                            onChange={(e) => setGenValues((prev) => ({ ...prev, [f.placeholder_name]: e.target.value }))}
                            className={`glass-input w-full px-3 py-1.5 rounded-xl text-xs ${isReadOnly ? 'bg-slate-100 text-slate-600' : ''}`}
                          />
                        ) : (
                          <input
                            type={f.field_type === 'DATE' ? 'date' : f.field_type === 'EMAIL' ? 'email' : f.field_type === 'NUMBER' ? 'number' : 'text'}
                            required={f.required}
                            readOnly={isReadOnly}
                            value={genValues[f.placeholder_name] || ''}
                            onChange={(e) => setGenValues((prev) => ({ ...prev, [f.placeholder_name]: e.target.value }))}
                            className={`glass-input w-full px-3 py-1.5 rounded-xl text-xs ${isReadOnly ? 'bg-slate-100 text-slate-600' : ''}`}
                          />
                        )}
                      </div>
                    );
                  })}
                </div>

                <input
                  type="text"
                  value={genRemarks}
                  onChange={(e) => setGenRemarks(e.target.value)}
                  placeholder="Optional internal HR remarks..."
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />

                <div className="flex flex-wrap items-center justify-end gap-2">
                  <button
                    type="button"
                    onClick={handlePreviewGeneration}
                    className="cursor-pointer px-4 py-2 rounded-xl bg-indigo-50 hover:bg-indigo-100 text-indigo-800 border border-indigo-200 text-xs font-bold flex items-center gap-1.5"
                  >
                    <Eye className="w-3.5 h-3.5" /> Preview Document
                  </button>
                  <button
                    type="submit"
                    disabled={generating}
                    className="cursor-pointer px-5 py-2 rounded-xl bg-[#16194F] hover:bg-[#1E2568] disabled:opacity-40 text-white text-xs font-bold shadow-xs"
                  >
                    {generating ? 'Generating Formatted PDF...' : 'Generate Final PDF'}
                  </button>
                </div>
              </div>
            )}
          </form>

          {genPreview && (
            <div className="p-4 rounded-xl bg-slate-50 border border-slate-200 space-y-2">
              <div className="text-xs font-bold text-[#16194F]">
                Document Preview — {genPreview.template_name} (v{genPreview.template_version}) for {genPreview.employee_name}
              </div>
              <div className="p-3 rounded-lg bg-white border border-slate-200 max-h-56 overflow-y-auto whitespace-pre-wrap text-xs font-serif text-slate-800">
                {(genPreview.preview_lines || []).join('\n')}
              </div>
            </div>
          )}

          {activeJob && (
            <div className="p-4 rounded-xl bg-white border border-slate-200 flex flex-wrap items-center justify-between gap-3 text-xs">
              <div>
                <div className="font-bold text-[#16194F]">
                  Job Status: <span className="font-mono">{activeJob.job_status}</span> · {activeJob.document_number}
                </div>
                {activeJob.job_error && <div className="text-red-600 text-[11px]">{activeJob.job_error}</div>}
              </div>
              {activeJob.job_status === 'COMPLETED' && (
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={() => api.downloadAutomatedDocument(activeJob.id, 'pdf', `${activeJob.document_number}.pdf`)}
                    className="cursor-pointer px-3 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white font-bold flex items-center gap-1"
                  >
                    <Download className="w-3.5 h-3.5" /> Download PDF
                  </button>
                  <button
                    type="button"
                    onClick={() => api.downloadAutomatedDocument(activeJob.id, 'docx', `${activeJob.document_number}.docx`)}
                    className="cursor-pointer px-3 py-1.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 font-bold flex items-center gap-1"
                  >
                    <Download className="w-3.5 h-3.5" /> Download DOCX
                  </button>
                </div>
              )}
            </div>
          )}
        </div>
      ) : subTab === 'history' ? (
        <div className="glass-panel rounded-2xl p-5 border border-white/80 space-y-4">
          <div className="flex flex-col sm:flex-row items-stretch sm:items-center justify-between gap-2">
            <div className="relative flex-1 max-w-xs">
              <Search className="w-4 h-4 text-slate-400 absolute left-3 top-2.5" />
              <input
                type="text"
                value={histSearch}
                onChange={(e) => setHistSearch(e.target.value)}
                placeholder="Search employee name, ID, or doc #..."
                className="glass-input pl-9 pr-3 py-2 rounded-xl text-xs w-full"
              />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <select value={histCat} onChange={(e) => setHistCat(e.target.value)} className="glass-input px-3 py-2 rounded-xl text-xs">
                <option value="ALL">All Categories</option>
                {categories.map((c) => (
                  <option key={c.code} value={c.code}>{c.name}</option>
                ))}
              </select>
              <select value={histStatus} onChange={(e) => setHistStatus(e.target.value)} className="glass-input px-3 py-2 rounded-xl text-xs">
                <option value="ALL">All Statuses</option>
                <option value="ISSUED">Issued</option>
                <option value="COMPLETED">Completed</option>
                <option value="FAILED">Failed</option>
                <option value="REVOKED">Revoked</option>
              </select>
            </div>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-200 text-slate-400 font-semibold">
                  <th className="pb-2">Document #</th>
                  <th className="pb-2">Employee</th>
                  <th className="pb-2">Type / Template</th>
                  <th className="pb-2">Generated</th>
                  <th className="pb-2">Status</th>
                  <th className="pb-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {filteredHistory.map((d) => (
                  <tr key={d.id} className="hover:bg-white/60">
                    <td className="py-2.5 font-mono font-bold text-slate-700">{d.document_number}</td>
                    <td className="py-2.5">
                      <div className="font-bold text-[#16194F]">{d.employee_name}</div>
                      <div className="text-[10px] font-mono text-slate-400">{d.employee_id || '-'}</div>
                    </td>
                    <td className="py-2.5">
                      <div className="font-semibold text-slate-700">{d.template_name} (v{d.template_version})</div>
                      <div className="text-[10px] text-slate-400">{d.document_type.replace(/_/g, ' ')}</div>
                    </td>
                    <td className="py-2.5 text-slate-500">
                      <div>{d.generated_at ? new Date(d.generated_at).toLocaleDateString() : '-'}</div>
                      <div className="text-[10px]">By {d.generated_by}</div>
                    </td>
                    <td className="py-2.5">
                      <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${
                        d.job_status === 'FAILED'
                          ? 'bg-red-100 text-red-700'
                          : d.status === 'ISSUED'
                          ? 'bg-emerald-100 text-emerald-800'
                          : 'bg-amber-100 text-amber-800'
                      }`}>
                        {d.job_status === 'FAILED' ? 'FAILED' : d.status}
                      </span>
                    </td>
                    <td className="py-2.5 text-right space-x-1">
                      {d.pdf_ready && (
                        <button
                          type="button"
                          onClick={() => api.downloadAutomatedDocument(d.id, 'pdf', `${d.document_number}.pdf`)}
                          className="cursor-pointer inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-emerald-50 hover:bg-emerald-100 text-emerald-800 text-[11px] font-bold"
                        >
                          <Download className="w-3 h-3" /> PDF
                        </button>
                      )}
                      {d.docx_ready && (
                        <button
                          type="button"
                          onClick={() => api.downloadAutomatedDocument(d.id, 'docx', `${d.document_number}.docx`)}
                          className="cursor-pointer inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-sky-50 hover:bg-sky-100 text-sky-800 text-[11px] font-bold"
                        >
                          <Download className="w-3 h-3" /> DOCX
                        </button>
                      )}
                      {d.job_status === 'FAILED' && (
                        <button
                          type="button"
                          onClick={async () => {
                            await api.retryDocumentJob(d.id);
                            await loadAll();
                          }}
                          className="cursor-pointer inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-amber-100 text-amber-800 text-[11px] font-bold"
                        >
                          <RotateCcw className="w-3 h-3" /> Retry
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={async () => {
                          const det = await api.getDocumentJobStatus(d.id);
                          setDetailDoc(det);
                        }}
                        className="cursor-pointer inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-700 text-[11px] font-bold"
                      >
                        <Eye className="w-3 h-3" /> Details
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : subTab === 'categories' ? (
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="glass-panel rounded-2xl p-5 border border-white/80">
            <h3 className="text-sm font-bold text-[#16194F] mb-3 flex items-center gap-1.5">
              <FolderPlus className="w-4 h-4 text-[#00A3E0]" />
              <span>Create Document Category</span>
            </h3>
            <form onSubmit={handleCreateCategory} className="space-y-3">
              <input
                type="text"
                required
                value={newCatName}
                onChange={(e) => setNewCatName(e.target.value)}
                placeholder="Category Name (e.g., Bonafide Certificate)"
                className="glass-input w-full px-3 py-2 rounded-xl text-xs"
              />
              <textarea
                rows={2}
                value={newCatDesc}
                onChange={(e) => setNewCatDesc(e.target.value)}
                placeholder="Description (optional)"
                className="glass-input w-full px-3 py-2 rounded-xl text-xs"
              />
              <button type="submit" className="cursor-pointer w-full py-2 rounded-xl text-xs font-bold bg-[#16194F] text-white">
                Add Category
              </button>
            </form>
          </div>
          <div className="lg:col-span-2 glass-panel rounded-2xl p-5 border border-white/80 space-y-2">
            <h3 className="text-sm font-bold text-[#16194F] mb-2">Document Categories ({categories.length})</h3>
            {categories.map((c) => (
              <div key={c.id} className="p-3 rounded-xl bg-white/75 border border-slate-200 flex items-center justify-between text-xs">
                <div>
                  <div className="font-bold text-[#16194F]">
                    {c.name} <span className="font-mono text-[10px] text-slate-400">({c.code})</span>
                  </div>
                  <div className="text-[11px] text-slate-500">{c.description || 'No description'}</div>
                </div>
                <button
                  type="button"
                  onClick={async () => {
                    await api.updateDocumentCategory(c.id, { is_active: !c.is_active });
                    await loadAll();
                  }}
                  className={`cursor-pointer px-2.5 py-1 rounded-lg text-[11px] font-bold ${
                    c.is_active ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-200 text-slate-600'
                  }`}
                >
                  {c.is_active ? 'Active' : 'Inactive'}
                </button>
              </div>
            ))}
          </div>
        </div>
      ) : (
        <div className="glass-panel rounded-2xl p-5 border border-white/80 max-w-2xl">
          <h3 className="text-sm font-bold text-[#16194F] mb-3 flex items-center gap-2">
            <Settings className="w-4 h-4 text-[#00A3E0]" />
            <span>Company Document Settings</span>
          </h3>
          <form onSubmit={handleSaveSettings} className="space-y-3">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Company Legal Name</label>
                <input
                  type="text"
                  required
                  value={compSettings.company_name}
                  onChange={(e) => setCompSettings((s) => ({ ...s, company_name: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Document Number Prefix</label>
                <input
                  type="text"
                  required
                  value={compSettings.document_number_prefix}
                  onChange={(e) => setCompSettings((s) => ({ ...s, document_number_prefix: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs font-mono"
                />
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Company Official Email</label>
                <input
                  type="email"
                  value={compSettings.company_email}
                  onChange={(e) => setCompSettings((s) => ({ ...s, company_email: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Company Phone</label>
                <input
                  type="text"
                  value={compSettings.company_phone}
                  onChange={(e) => setCompSettings((s) => ({ ...s, company_phone: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Company Website</label>
                <input
                  type="text"
                  value={compSettings.company_website}
                  onChange={(e) => setCompSettings((s) => ({ ...s, company_website: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div>
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Default Signatory Name</label>
                <input
                  type="text"
                  value={compSettings.default_signatory_name}
                  onChange={(e) => setCompSettings((s) => ({ ...s, default_signatory_name: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div className="sm:col-span-2">
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Default Signatory Designation</label>
                <input
                  type="text"
                  value={compSettings.default_signatory_designation}
                  onChange={(e) => setCompSettings((s) => ({ ...s, default_signatory_designation: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
              <div className="sm:col-span-2">
                <label className="text-[11px] font-bold text-slate-600 block mb-1">Registered Company Address</label>
                <textarea
                  rows={2}
                  value={compSettings.company_address}
                  onChange={(e) => setCompSettings((s) => ({ ...s, company_address: e.target.value }))}
                  className="glass-input w-full px-3 py-2 rounded-xl text-xs"
                />
              </div>
            </div>
            <button
              type="submit"
              disabled={savingSettings}
              className="cursor-pointer px-5 py-2 rounded-xl bg-[#16194F] hover:bg-[#1E2568] text-white text-xs font-bold"
            >
              {savingSettings ? 'Saving...' : 'Save Company Settings'}
            </button>
          </form>
        </div>
      )}

      {/* Document Details & Audit Modal */}
      {detailDoc && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4">
          <div className="bg-white w-full max-w-xl rounded-2xl shadow-2xl border border-slate-200 overflow-hidden">
            <div className="px-5 py-3.5 bg-[#16194F] text-white flex items-center justify-between">
              <div className="text-sm font-bold">{detailDoc.document_number} — {detailDoc.employee_name}</div>
              <button type="button" onClick={() => setDetailDoc(null)} className="cursor-pointer p-1"><X className="w-4 h-4" /></button>
            </div>
            <div className="p-5 space-y-3 max-h-[65vh] overflow-y-auto text-xs">
              <div className="grid grid-cols-2 gap-2 bg-slate-50 p-3 rounded-xl border border-slate-200">
                <div><strong>Template:</strong> {detailDoc.template_name} (v{detailDoc.template_version})</div>
                <div><strong>Status:</strong> {detailDoc.status} ({detailDoc.job_status})</div>
                <div><strong>Employee ID:</strong> {detailDoc.employee_id}</div>
                <div><strong>Generated By:</strong> {detailDoc.generated_by}</div>
              </div>
              <div>
                <div className="font-bold text-[#16194F] mb-1">Field Snapshot Used</div>
                <pre className="p-2.5 rounded-lg bg-slate-50 border border-slate-200 text-[11px] overflow-x-auto">
                  {JSON.stringify(detailDoc.field_values_snapshot || {}, null, 2)}
                </pre>
              </div>
              {detailDoc.audit_logs?.length > 0 && (
                <div>
                  <div className="font-bold text-[#16194F] mb-1">Document Audit Trail</div>
                  <div className="space-y-1">
                    {detailDoc.audit_logs.map((a: any) => (
                      <div key={a.id} className="p-2 rounded-lg bg-slate-50 border border-slate-100 flex justify-between text-[11px]">
                        <span className="font-semibold">{a.action}</span>
                        <span className="text-slate-500">{a.performed_by} · {a.timestamp ? new Date(a.timestamp).toLocaleString() : ''}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
            <div className="px-5 py-3 bg-slate-50 border-t border-slate-200 flex justify-between">
              <button
                type="button"
                onClick={async () => {
                  await api.reissueDocument(detailDoc.id);
                  setDetailDoc(null);
                  setNotice('Document reissued as a new PDF record.');
                  await loadAll();
                }}
                className="cursor-pointer px-3 py-1.5 rounded-xl bg-amber-100 text-amber-900 text-xs font-bold"
              >
                Reissue New Version
              </button>
              <button type="button" onClick={() => setDetailDoc(null)} className="cursor-pointer px-4 py-1.5 rounded-xl bg-[#16194F] text-white text-xs font-bold">
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
